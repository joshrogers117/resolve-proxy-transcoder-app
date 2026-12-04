import Foundation
import os

/// Manages a Python subprocess that bridges to the Resolve proxy transcode engine.
/// Communication uses JSON-RPC over stdin/stdout.
///
/// Requests are correlated by ID. The bridge can handle concurrent requests:
/// while a streaming method (render) is in progress, interrupt methods
/// (cancel, check_resolve) can still be sent and will receive responses.
final class PythonBridge: @unchecked Sendable {
    private var process: Process?
    private var stdinHandle: FileHandle?

    /// Protects process lifecycle (start/stop) and request ID generation
    private let processLock = NSLock()

    /// Protects stdin writes
    private let writeLock = NSLock()

    private var requestId = 0
    private let logger = Logger(subsystem: "com.proxytranscoder", category: "PythonBridge")

    /// Pending response continuations, keyed by request ID
    private var pendingRequests: [Int: PendingRequest] = [:]
    private let pendingLock = NSLock()

    /// Reader task that continuously reads stdout and dispatches responses
    private var readerTask: Thread?

    deinit {
        stop()
    }

    // MARK: - Types

    private enum PendingRequest {
        /// Standard request: delivers the final response
        case standard(CheckedContinuation<Data, Error>)
        /// Streaming request: delivers progress updates and the final response
        case streaming(
            onProgress: @MainActor (ProgressUpdate) -> Void,
            continuation: CheckedContinuation<Data, Error>
        )
    }

    // MARK: - Process Lifecycle

    private func findPython() -> String? {
        // Prefer DaVinci Resolve's own bundled universal Python 3 so users on
        // Resolve 20/21+ don't need a separate Python install. Fall back to
        // Homebrew / python.org before /usr/bin/python3 (which is only a CLT
        // install stub on a fresh Mac).
        let candidates = [
            "/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Resources/ResolvePython/ResolvePython",
            "/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Applications/ResolvePython",
            "/opt/homebrew/bin/python3",
            "/usr/local/bin/python3",
            "/Library/Frameworks/Python.framework/Versions/Current/bin/python3",
            "/usr/bin/python3",
        ]
        for path in candidates {
            if FileManager.default.isExecutableFile(atPath: path) {
                return path
            }
        }
        return nil
    }

    private func bridgeScriptPath() -> String? {
        if let bundlePath = Bundle.main.path(forResource: "bridge", ofType: "py", inDirectory: "PythonBridge") {
            return bundlePath
        }
        let execURL = URL(fileURLWithPath: CommandLine.arguments[0])
        let devPath = execURL
            .deletingLastPathComponent()
            .appendingPathComponent("../Resources/PythonBridge/bridge.py")
            .path
        if FileManager.default.fileExists(atPath: devPath) {
            return devPath
        }
        return nil
    }

    private func ensureStarted() throws {
        processLock.lock()
        defer { processLock.unlock() }

        guard process == nil else { return }

        // A write to a bridge that just died must fail with EPIPE (handled
        // below), not kill the app with SIGPIPE.
        signal(SIGPIPE, SIG_IGN)

        guard let pythonPath = findPython() else {
            throw BridgeError.pythonNotFound
        }

        guard let scriptPath = bridgeScriptPath() else {
            throw BridgeError.bridgeScriptNotFound
        }

        logger.info("Starting Python bridge: \(pythonPath) \(scriptPath)")

        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: pythonPath)
        // -B + PYTHONDONTWRITEBYTECODE prevent Python from writing __pycache__
        // inside the signed .app bundle, which would invalidate its code signature.
        proc.arguments = ["-B", "-u", scriptPath]

        var env = ProcessInfo.processInfo.environment
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        let apiPath = env["RESOLVE_SCRIPT_API"]
            ?? "/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting"
        let modulesPath = "\(apiPath)/Modules"
        if let existingPythonPath = env["PYTHONPATH"] {
            env["PYTHONPATH"] = "\(modulesPath):\(existingPythonPath)"
        } else {
            env["PYTHONPATH"] = modulesPath
        }
        proc.environment = env

        let stdinPipe = Pipe()
        let stdoutPipe = Pipe()
        let stderrPipe = Pipe()

        proc.standardInput = stdinPipe
        proc.standardOutput = stdoutPipe
        proc.standardError = stderrPipe

        stderrPipe.fileHandleForReading.readabilityHandler = { [weak self] handle in
            let data = handle.availableData
            if let str = String(data: data, encoding: .utf8), !str.isEmpty {
                self?.logger.debug("Python: \(str)")
            }
        }

        proc.terminationHandler = { [weak self] proc in
            self?.logger.info("Python bridge exited with code \(proc.terminationStatus)")
            self?.handleProcessExit()
        }

        try proc.run()

        self.process = proc
        self.stdinHandle = stdinPipe.fileHandleForWriting

        logger.info("Python bridge started (PID \(proc.processIdentifier))")

        // Start the reader thread
        startReader(handle: stdoutPipe.fileHandleForReading)
    }

    private func handleProcessExit() {
        processLock.lock()
        process = nil
        stdinHandle = nil
        processLock.unlock()

        // Fail all pending requests
        pendingLock.lock()
        let pending = pendingRequests
        pendingRequests.removeAll()
        pendingLock.unlock()

        for (_, req) in pending {
            switch req {
            case .standard(let continuation):
                continuation.resume(throwing: BridgeError.processExited)
            case .streaming(_, let continuation):
                continuation.resume(throwing: BridgeError.processExited)
            }
        }
    }

    /// SIGTERM the bridge (its handler finishes an in-flight folder move and
    /// flushes the reorganize log), waiting up to `timeout` before SIGKILL so
    /// quitting can never hang on a stuck Python process.
    func stop(timeout: TimeInterval = 10) {
        processLock.lock()
        let proc = process
        processLock.unlock()

        guard let proc, proc.isRunning else { return }
        proc.terminate()
        let deadline = Date().addingTimeInterval(timeout)
        while proc.isRunning && Date() < deadline {
            usleep(50_000)
        }
        if proc.isRunning {
            logger.error("Python bridge ignored SIGTERM; killing it")
            kill(proc.processIdentifier, SIGKILL)
            proc.waitUntilExit()
        }
    }

    // MARK: - Reader Thread

    private func startReader(handle: FileHandle) {
        let thread = Thread { [weak self] in
            self?.readerLoop(handle: handle)
        }
        thread.name = "PythonBridge.reader"
        thread.qualityOfService = .userInitiated
        readerTask = thread
        thread.start()
    }

    private func readerLoop(handle: FileHandle) {
        var buffer = Data()

        while true {
            let chunk = handle.availableData
            if chunk.isEmpty {
                // EOF — process exited
                return
            }
            buffer.append(chunk)

            // Process all complete lines in the buffer
            while let newlineIndex = buffer.firstIndex(of: UInt8(ascii: "\n")) {
                let lineData = Data(buffer[buffer.startIndex..<newlineIndex])
                buffer = Data(buffer[buffer.index(after: newlineIndex)...])
                handleResponseLine(lineData)
            }
        }
    }

    private func handleResponseLine(_ data: Data) {
        // Stray output (a library print, a blank line) is logged and skipped;
        // the request it might belong to still ends via its timeout.
        guard !data.allSatisfy({ $0 == UInt8(ascii: " ") || $0 == UInt8(ascii: "\r") }) else { return }
        guard let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            let preview = String(decoding: data.prefix(200), as: UTF8.self)
            logger.error("Non-JSON line from Python bridge: \(preview, privacy: .public)")
            return
        }

        guard let reqId = json["id"] as? Int else {
            logger.warning("Response without valid id")
            return
        }

        // Check if this is a progress update (streaming)
        if let progressDict = json["progress"] as? [String: Any] {
            pendingLock.lock()
            let pending = pendingRequests[reqId]
            pendingLock.unlock()

            if case .streaming(let onProgress, _) = pending {
                let pct = progressDict["pct"] as? Int ?? 0
                let message = progressDict["message"] as? String ?? ""

                var timelines: [TimelineInfo]?
                if let tlArray = progressDict["timelines"] as? [[String: Any]] {
                    timelines = tlArray.map { tl in
                        TimelineInfo(
                            name: tl["name"] as? String ?? "",
                            cameraLabel: tl["camera_label"] as? String ?? "",
                            clipCount: tl["clip_count"] as? Int ?? 0,
                            resolution: tl["resolution"] as? String ?? "",
                            fps: tl["fps"] as? Double ?? 0
                        )
                    }
                }

                var jobs: [JobProgress]?
                if let jobArray = progressDict["jobs"] as? [[String: Any]] {
                    jobs = jobArray.enumerated().map { (index, j) in
                        JobProgress(
                            id: "\(index)_\(j["name"] as? String ?? "")",
                            name: j["name"] as? String ?? "",
                            status: j["status"] as? String ?? "queued",
                            pct: j["pct"] as? Int ?? 0,
                            timeTakenSeconds: j["time_taken_s"] as? Double,
                            renderFps: j["render_fps"] as? Double
                        )
                    }
                }

                let etaSeconds = progressDict["eta_seconds"] as? Int

                let update = ProgressUpdate(pct: pct, message: message, timelines: timelines,
                                            jobs: jobs, etaSeconds: etaSeconds)
                Task { @MainActor in onProgress(update) }
            }
            return
        }

        // This is a final response — remove from pending and deliver
        pendingLock.lock()
        let pending = pendingRequests.removeValue(forKey: reqId)
        pendingLock.unlock()

        guard let pending else {
            logger.warning("Response for unknown request id \(reqId)")
            return
        }

        let continuation: CheckedContinuation<Data, Error>
        switch pending {
        case .standard(let c): continuation = c
        case .streaming(_, let c): continuation = c
        }

        continuation.resume(returning: data)
    }

    // MARK: - Communication

    /// Methods that walk a whole drive or wait on Resolve importing media.
    private static let longMethods: Set<String> = [
        "scan", "preflight", "refresh_destination", "reorganize_plan",
        "check_output_profile", "render_options", "detect_job_name", "detect_reorg_log",
    ]

    /// How long a non-streaming request may wait for its answer before it
    /// fails with `BridgeError.timeout` (so a hung bridge never freezes the UI).
    static func timeout(for method: String) -> TimeInterval {
        longMethods.contains(method) ? 300 : 60
    }

    /// Send a JSON-RPC request and decode the response.
    func send<T: Decodable>(method: String, params: [String: Any] = [:],
                            timeout: TimeInterval? = nil) async throws -> T {
        try ensureStarted()

        let id = nextRequestId()
        let limit = timeout ?? Self.timeout(for: method)

        let responseData: Data = try await withCheckedThrowingContinuation { continuation in
            pendingLock.lock()
            pendingRequests[id] = .standard(continuation)
            pendingLock.unlock()

            do {
                try writeRequest(id: id, method: method, params: params)
            } catch {
                failPending(id: id, with: error)
                return
            }

            DispatchQueue.global(qos: .utility).asyncAfter(deadline: .now() + limit) { [weak self] in
                self?.failPending(id: id, with: BridgeError.timeout(method: method, seconds: Int(limit)))
            }
        }

        return try decodeResponse(data: responseData)
    }

    /// Fire-and-forget request (e.g. cancel while the app quits). Its reply,
    /// if any, is ignored as an unknown id.
    func sendWithoutReply(method: String, params: [String: Any] = [:]) {
        processLock.lock()
        let running = process != nil
        processLock.unlock()
        guard running else { return }
        try? writeRequest(id: nextRequestId(), method: method, params: params)
    }

    /// Resume a still-pending request with `error` (no-op once answered).
    private func failPending(id: Int, with error: Error) {
        pendingLock.lock()
        let removed = pendingRequests.removeValue(forKey: id)
        pendingLock.unlock()
        switch removed {
        case .standard(let c)?: c.resume(throwing: error)
        case .streaming(_, let c)?: c.resume(throwing: error)
        case nil: break
        }
    }

    /// Send a streaming JSON-RPC request. Progress updates are delivered via the callback.
    func sendStreaming<T: Decodable>(
        method: String,
        params: [String: Any] = [:],
        onProgress: @escaping @MainActor (ProgressUpdate) -> Void
    ) async throws -> T {
        try ensureStarted()

        let id = nextRequestId()

        let responseData: Data = try await withCheckedThrowingContinuation { continuation in
            pendingLock.lock()
            pendingRequests[id] = .streaming(onProgress: onProgress, continuation: continuation)
            pendingLock.unlock()

            do {
                try writeRequest(id: id, method: method, params: params)
            } catch {
                failPending(id: id, with: error)
            }
        }

        return try decodeResponse(data: responseData)
    }

    // MARK: - Helpers

    private func nextRequestId() -> Int {
        processLock.lock()
        defer { processLock.unlock() }
        requestId += 1
        return requestId
    }

    private func writeRequest(id: Int, method: String, params: [String: Any]) throws {
        // stdinHandle is owned by processLock (start/exit swap it); read it
        // under that lock, then serialize the write itself under writeLock.
        processLock.lock()
        let handle = stdinHandle
        processLock.unlock()
        guard let stdin = handle else {
            throw BridgeError.notRunning
        }
        writeLock.lock()
        defer { writeLock.unlock() }

        let request: [String: Any] = [
            "id": id,
            "method": method,
            "params": params,
        ]
        let requestData = try JSONSerialization.data(withJSONObject: request)
        var lineData = requestData
        lineData.append(contentsOf: [UInt8(ascii: "\n")])
        do {
            // Throws (instead of raising an ObjC exception) on a closed pipe.
            try stdin.write(contentsOf: lineData)
        } catch {
            logger.error("Couldn't write to the Python bridge: \(error.localizedDescription, privacy: .public)")
            throw BridgeError.notRunning
        }
    }

    private func decodeResponse<T: Decodable>(data: Data) throws -> T {
        guard let json = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            throw BridgeError.invalidResponse
        }

        if let error = json["error"] as? [String: Any] {
            let message = error["message"] as? String ?? "Unknown error"
            throw BridgeError.pythonError(message)
        }

        guard let result = json["result"] else {
            throw BridgeError.invalidResponse
        }

        let resultData = try JSONSerialization.data(withJSONObject: result)
        return try JSONDecoder().decode(T.self, from: resultData)
    }
}

// MARK: - Types

struct ProgressUpdate {
    let pct: Int
    let message: String
    let timelines: [TimelineInfo]?
    let jobs: [JobProgress]?
    let etaSeconds: Int?
}

struct TimelineInfo {
    let name: String
    let cameraLabel: String
    let clipCount: Int
    let resolution: String
    let fps: Double
}

struct JobProgress: Identifiable {
    let id: String
    let name: String
    let status: String  // "queued", "rendering", "complete", "failed"
    let pct: Int
    let timeTakenSeconds: Double?
    let renderFps: Double?
}

// MARK: - Errors

enum BridgeError: LocalizedError {
    case pythonNotFound
    case bridgeScriptNotFound
    case notRunning
    case invalidResponse
    case processExited
    case timeout(method: String, seconds: Int)
    case pythonError(String)

    var errorDescription: String? {
        switch self {
        case .pythonNotFound:
            return "Python 3 not found. Install DaVinci Resolve Studio (which includes ResolvePython) or install Python 3 from python.org / Homebrew."
        case .bridgeScriptNotFound:
            return "Bridge script not found in app bundle."
        case .notRunning:
            return "Python bridge is not running."
        case .invalidResponse:
            return "Invalid response from Python bridge."
        case .processExited:
            return "Python bridge process exited unexpectedly."
        case .timeout(let method, let seconds):
            return "The Python bridge didn't answer “\(method)” within \(seconds) seconds. Check the bridge log (Help ▸ Open Bridge Log…)."
        case .pythonError(let message):
            return message
        }
    }
}
