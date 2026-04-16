import Foundation
import Observation

enum WorkflowStep: Equatable {
    case folderSelection
    case scanning
    case scanResults
    case reorganizing
    case reorganizeComplete
    case preflighting
    case preflightResults
    case rendering
    case renderComplete
    case error
}

// MARK: - Detection Models

struct EvidenceItem: Codable {
    let method: String
    let source: String
    let confidence: String
}

struct CameraCandidate: Codable {
    let cameraType: String
    let cameraLabel: String

    enum CodingKeys: String, CodingKey {
        case cameraType = "camera_type"
        case cameraLabel = "camera_label"
    }
}

struct DetectionInfo: Codable {
    let confidence: String
    let cameraType: String
    let cameraLabel: String
    let evidence: [EvidenceItem]
    let candidates: [CameraCandidate]
    let conflictReason: String?
    let mediaKind: String?

    enum CodingKeys: String, CodingKey {
        case confidence, evidence, candidates
        case cameraType = "camera_type"
        case cameraLabel = "camera_label"
        case conflictReason = "conflict_reason"
        case mediaKind = "media_kind"
    }
}

// MARK: - Scan Models

struct ClipInfo: Codable, Identifiable {
    let filename: String
    let path: String
    let `extension`: String
    let resolution: String?
    let fps: Double?
    let audioChannels: Int?
    let codec: String?

    var id: String { path }

    enum CodingKeys: String, CodingKey {
        case filename, path, resolution, fps, codec
        case `extension` = "extension"
        case audioChannels = "audio_channels"
    }
}

struct CardInfo: Codable, Identifiable {
    let cardId: String
    let cardPath: String
    let cameraType: String
    let cameraLabel: String
    let clipCount: Int
    let alreadyProxied: Bool
    let proxiedCount: Int
    let clips: [ClipInfo]
    // Detection evidence (Phase 1)
    let detection: DetectionInfo?
    // Card identity collision tracking (Phase 2)
    let offloadIndex: Int?
    let collisionWarning: String?
    // Proxy status (Phase 3): "none", "partial", "complete"
    let proxyStatus: String?
    let proxyFolder: String?

    var id: String { "\(cameraType)_\(cardId)_\(cardPath)" }

    /// True if detection confidence is uncertain (inferred, unresolved, or conflicting)
    var hasDetectionWarning: Bool {
        guard let d = detection else { return false }
        return d.confidence == "inferred" || d.confidence == "unresolved" || d.confidence == "conflicting"
    }

    /// Display label incorporating offload index when there are collisions
    var displayLabel: String {
        if let idx = offloadIndex {
            return "\(cardId) · Offload \(idx)"
        }
        return cardId
    }

    enum CodingKeys: String, CodingKey {
        case cardId = "card_id"
        case cardPath = "card_path"
        case cameraType = "camera_type"
        case cameraLabel = "camera_label"
        case clipCount = "clip_count"
        case alreadyProxied = "already_proxied"
        case proxiedCount = "proxied_count"
        case clips, detection
        case offloadIndex = "offload_index"
        case collisionWarning = "collision_warning"
        case proxyStatus = "proxy_status"
        case proxyFolder = "proxy_folder"
    }
}

struct ScanResult: Codable {
    let cards: [CardInfo]
}

// MARK: - Preflight Models

struct SkippedCardInfo: Codable, Identifiable {
    let cardId: String
    let cameraLabel: String
    let clipCount: Int
    let reason: String

    var id: String { "\(cameraLabel)_\(cardId)" }

    enum CodingKeys: String, CodingKey {
        case cardId = "card_id"
        case cameraLabel = "camera_label"
        case clipCount = "clip_count"
        case reason
    }
}

struct PreflightResult: Codable {
    let passed: Bool
    let warnings: [String]
    let errors: [String]
    let totalClips: Int
    let totalCards: Int
    let estimatedSizeGb: Double
    let availableSizeGb: Double
    let cameraSummary: [String: Int]
    let cards: [CardInfo]
    let outputPath: String
    let skippedCards: [SkippedCardInfo]?

    enum CodingKeys: String, CodingKey {
        case passed, warnings, errors, cards
        case totalClips = "total_clips"
        case totalCards = "total_cards"
        case estimatedSizeGb = "estimated_size_gb"
        case availableSizeGb = "available_size_gb"
        case cameraSummary = "camera_summary"
        case outputPath = "output_path"
        case skippedCards = "skipped_cards"
    }
}

// MARK: - Render Models

struct RenderResultItem: Codable, Identifiable {
    let timelineName: String
    let cardId: String
    let cameraLabel: String
    let outputDir: String?
    let sourceClipCount: Int
    let outputClipCount: Int
    let success: Bool
    let error: String?

    var id: String { timelineName }

    enum CodingKeys: String, CodingKey {
        case timelineName = "timeline_name"
        case cardId = "card_id"
        case cameraLabel = "camera_label"
        case outputDir = "output_dir"
        case sourceClipCount = "source_clip_count"
        case outputClipCount = "output_clip_count"
        case success, error
    }
}

struct RenderResult: Codable {
    let results: [RenderResultItem]
    let totalRendered: Int
    let totalFailed: Int

    enum CodingKeys: String, CodingKey {
        case results
        case totalRendered = "total_rendered"
        case totalFailed = "total_failed"
    }
}

// MARK: - Resolve Status

struct ResolveStatus: Codable {
    let connected: Bool
    let version: String?
}

// MARK: - Cancel Response

struct CancelResponse: Codable {
    let cancelled: Bool
}

// MARK: - Reorganize Models

struct ReorgMoveInfo: Codable, Identifiable {
    let source: String
    let destination: String
    let mediaType: String
    let cameraModel: String
    let reel: String
    let date: String
    let fileCount: Int

    var id: String { source }

    enum CodingKeys: String, CodingKey {
        case source, destination, reel, date
        case mediaType = "media_type"
        case cameraModel = "camera_model"
        case fileCount = "file_count"
    }
}

struct ReorgConflictInfo: Codable, Identifiable {
    let moveIndices: [Int]
    let destination: String
    let conflictType: String

    var id: String { destination }

    enum CodingKeys: String, CodingKey {
        case destination
        case moveIndices = "move_indices"
        case conflictType = "conflict_type"
    }
}

struct ReorgPlanResult: Codable {
    let jobName: String
    let rootPath: String
    let moves: [ReorgMoveInfo]
    let warnings: [String]
    let conflicts: [ReorgConflictInfo]?

    enum CodingKeys: String, CodingKey {
        case moves, warnings, conflicts
        case jobName = "job_name"
        case rootPath = "root_path"
    }
}

struct JobNameResult: Codable {
    let jobName: String

    enum CodingKeys: String, CodingKey {
        case jobName = "job_name"
    }
}

struct ReorgLogInfo: Codable {
    let found: Bool
    let logPath: String?
    let jobName: String?
    let timestamp: String?
    let moveCount: Int?

    enum CodingKeys: String, CodingKey {
        case found
        case logPath = "log_path"
        case jobName = "job_name"
        case timestamp
        case moveCount = "move_count"
    }
}

struct ReorgExecuteResult: Codable {
    let success: Bool
    let movesCompleted: Int
    let totalMoves: Int
    let errors: [String]
    let logPath: String?

    enum CodingKeys: String, CodingKey {
        case success, errors
        case movesCompleted = "moves_completed"
        case totalMoves = "total_moves"
        case logPath = "log_path"
    }
}

// MARK: - App State

@MainActor
@Observable
final class AppState {
    var step: WorkflowStep = .folderSelection
    var selectedFolder: URL?

    // Scan
    var cards: [CardInfo] = []

    // Preflight
    var preflightResult: PreflightResult?

    // Render
    var renderProgress: Int = 0
    var renderMessage: String = ""
    var renderTimelines: [TimelineInfo] = []
    var renderJobs: [JobProgress] = []
    var renderEtaSeconds: Int?
    var renderResult: RenderResult?

    // Reorganize
    var reorgPlan: ReorgPlanResult?
    var reorgJobName: String = ""
    var reorgProgress: Int = 0
    var reorgMessage: String = ""
    var reorgResult: ReorgExecuteResult?
    var detectedReorgLog: ReorgLogInfo?

    // Output routing
    var outputMode: String = "sibling" {  // "sibling" or "custom_root"
        didSet {
            if outputMode != "custom_root" { customOutputError = nil }
            scheduleDestinationPreflightRefresh()
        }
    }
    var customOutputPath: String? {
        didSet {
            validateCustomOutput()
            scheduleDestinationPreflightRefresh()
        }
    }
    var customOutputError: String?
    var isRefreshingPreflight: Bool = false
    private var preflightRefreshTask: Task<Void, Never>?

    // Resolve connection
    var resolveConnected: Bool = false
    var resolveVersion: String?

    // Error
    var errorMessage: String?

    nonisolated let bridge = PythonBridge()
    private var resolveMonitorTask: Task<Void, Never>?

    init() {
        startResolveMonitor()
    }

    // MARK: - Resolve Monitor

    func startResolveMonitor() {
        resolveMonitorTask?.cancel()
        resolveMonitorTask = Task { [weak self] in
            while !Task.isCancelled {
                guard let self else { return }
                if step != .rendering {
                    await checkResolveConnection()
                }
                try? await Task.sleep(for: .seconds(5))
            }
        }
    }

    private func checkResolveConnection() async {
        do {
            let status: ResolveStatus = try await bridge.send(method: "check_resolve")
            resolveConnected = status.connected
            resolveVersion = status.version
        } catch {
            resolveConnected = false
            resolveVersion = nil
        }
    }

    // MARK: - Workflow Actions

    func scan(folder: URL) async {
        selectedFolder = folder
        step = .scanning
        errorMessage = nil

        do {
            let result: ScanResult = try await bridge.send(method: "scan", params: ["path": folder.path])

            if result.cards.isEmpty {
                errorMessage = "No camera cards found in the selected folder."
                step = .error
            } else {
                cards = result.cards
                // Check for a previous reorganization log (enables cross-session undo)
                await detectReorgLog()
                step = .scanResults
            }
        } catch {
            errorMessage = error.localizedDescription
            step = .error
        }
    }

    func runPreflight(outputPath: String? = nil) async {
        step = .preflighting
        errorMessage = nil

        do {
            var params: [String: Any] = [:]
            if let outputPath {
                params["output_path"] = outputPath
            }

            let result: PreflightResult = try await bridge.send(method: "preflight", params: params)
            preflightResult = result
            cards = result.cards
            step = .preflightResults
        } catch {
            errorMessage = error.localizedDescription
            step = .error
        }
    }

    /// Re-run preflight in place to refresh disk-space numbers when the user
    /// changes output destination. Does NOT flip `step`, so the preflight
    /// screen stays visible; `isRefreshingPreflight` lets the UI show a
    /// spinner. Coalesces rapid triggers (toggle + path change) via a
    /// short debounce and cancels any in-flight refresh.
    func scheduleDestinationPreflightRefresh() {
        guard step == .preflightResults else { return }
        if outputMode == "custom_root" && customOutputPath == nil { return }
        preflightRefreshTask?.cancel()
        preflightRefreshTask = Task { [weak self] in
            try? await Task.sleep(nanoseconds: 150_000_000)  // 150ms debounce
            if Task.isCancelled { return }
            await self?.refreshPreflightForDestination()
        }
    }

    private func refreshPreflightForDestination() async {
        isRefreshingPreflight = true
        defer { isRefreshingPreflight = false }
        do {
            var params: [String: Any] = [:]
            if outputMode == "custom_root", let customPath = customOutputPath {
                params["output_path"] = customPath
            }
            let result: PreflightResult = try await bridge.send(method: "preflight", params: params)
            preflightResult = result
            cards = result.cards
        } catch {
            // Silent refresh failure — preserve existing preflight result
            // and surface a lightweight error the UI can show inline.
            errorMessage = error.localizedDescription
        }
    }

    func startRender() async {
        step = .rendering
        renderProgress = 0
        renderMessage = "Starting render..."
        renderResult = nil
        errorMessage = nil

        do {
            var params: [String: Any] = [:]
            if outputMode == "custom_root", let customPath = customOutputPath {
                params["output_path"] = customPath
            } else if let outputPath = preflightResult?.outputPath {
                params["output_path"] = outputPath
            }
            params["output_mode"] = outputMode

            let result: RenderResult = try await bridge.sendStreaming(
                method: "render",
                params: params
            ) { [weak self] update in
                // This closure is dispatched to main by PythonBridge
                self?.renderProgress = update.pct
                self?.renderMessage = update.message
                if let timelines = update.timelines {
                    self?.renderTimelines = timelines
                }
                if let jobs = update.jobs {
                    self?.renderJobs = jobs
                }
                self?.renderEtaSeconds = update.etaSeconds
            }

            renderResult = result
            renderProgress = 100
            renderMessage = "Render complete"
            step = .renderComplete
        } catch {
            errorMessage = error.localizedDescription
            step = .error
        }
    }

    // MARK: - Reorganize Actions

    func detectReorgLog() async {
        guard let folder = selectedFolder else { return }
        do {
            let result: ReorgLogInfo = try await bridge.send(
                method: "detect_reorg_log",
                params: ["path": folder.path]
            )
            detectedReorgLog = result.found ? result : nil
        } catch {
            detectedReorgLog = nil
        }
    }

    func detectJobName() async {
        guard let folder = selectedFolder else { return }
        do {
            let result: JobNameResult = try await bridge.send(
                method: "detect_job_name",
                params: ["path": folder.path]
            )
            reorgJobName = result.jobName
        } catch {
            // Fallback to folder name
            reorgJobName = folder.lastPathComponent
        }
    }

    func buildReorgPlan(jobName: String? = nil) async {
        guard let folder = selectedFolder else { return }
        errorMessage = nil

        do {
            var params: [String: Any] = ["path": folder.path]
            if let jobName, !jobName.isEmpty {
                params["job_name"] = jobName
            }

            let plan: ReorgPlanResult = try await bridge.send(
                method: "reorganize_plan",
                params: params
            )
            reorgPlan = plan
            reorgJobName = plan.jobName
        } catch {
            errorMessage = error.localizedDescription
            step = .error
        }
    }

    func executeReorganize() async {
        guard reorgPlan != nil else { return }
        step = .reorganizing
        reorgProgress = 0
        reorgMessage = "Starting reorganization..."
        reorgResult = nil
        errorMessage = nil

        do {
            var params: [String: Any] = [:]
            if let folder = selectedFolder {
                params["path"] = folder.path
            }
            if !reorgJobName.isEmpty {
                params["job_name"] = reorgJobName
            }

            let result: ReorgExecuteResult = try await bridge.sendStreaming(
                method: "reorganize_execute",
                params: params
            ) { [weak self] update in
                self?.reorgProgress = update.pct
                self?.reorgMessage = update.message
            }

            reorgResult = result
            reorgProgress = 100
            reorgMessage = "Reorganization complete"
            step = .reorganizeComplete
        } catch {
            errorMessage = error.localizedDescription
            step = .error
        }
    }

    func undoReorganize(logPath: String? = nil) async {
        guard let path = logPath ?? reorgResult?.logPath ?? detectedReorgLog?.logPath else { return }
        step = .reorganizing
        reorgProgress = 0
        reorgMessage = "Undoing reorganization..."
        reorgResult = nil
        errorMessage = nil

        do {
            let result: ReorgExecuteResult = try await bridge.sendStreaming(
                method: "reorganize_undo",
                params: ["log_path": path]
            ) { [weak self] update in
                self?.reorgProgress = update.pct
                self?.reorgMessage = update.message
            }

            if result.success {
                // Undo succeeded — go back to folder selection to re-scan
                reset()
            } else {
                reorgResult = result
                reorgProgress = 100
                reorgMessage = "Undo completed with errors"
                step = .reorganizeComplete
            }
        } catch {
            errorMessage = error.localizedDescription
            step = .error
        }
    }

    func cancelRender() async {
        do {
            let _: CancelResponse = try await bridge.send(method: "cancel")
        } catch {
            // Best effort
        }
        renderMessage = "Cancelling..."
    }

    // MARK: - Output Validation

    func validateCustomOutput() {
        guard let path = customOutputPath else {
            customOutputError = nil
            return
        }

        let url = URL(fileURLWithPath: path)
        let fm = FileManager.default

        // Check directory exists and is writable (isWritableFile is unreliable on dirs)
        var isDir: ObjCBool = false
        guard fm.fileExists(atPath: path, isDirectory: &isDir), isDir.boolValue else {
            customOutputError = "Folder does not exist"
            return
        }
        let testFile = url.appendingPathComponent(".proxy_write_test")
        if !fm.createFile(atPath: testFile.path, contents: nil) {
            customOutputError = "Folder is not writable"
            return
        }
        try? fm.removeItem(at: testFile)

        // Check disk space against preflight estimate
        if let pf = preflightResult,
           let values = try? url.resourceValues(forKeys: [.volumeAvailableCapacityForImportantUsageKey]),
           let available = values.volumeAvailableCapacityForImportantUsage {
            let availableGb = Double(available) / 1_073_741_824
            if availableGb < pf.estimatedSizeGb {
                customOutputError = String(format: "Only %.1f GB available, need ~%.1f GB", availableGb, pf.estimatedSizeGb)
                return
            }
        }

        customOutputError = nil
    }

    /// Whether the render button should be enabled
    var canStartRender: Bool {
        guard preflightResult?.passed == true else { return false }
        if outputMode == "custom_root" {
            return customOutputPath != nil && customOutputError == nil
        }
        return true
    }

    // MARK: - Navigation

    /// True when it's safe to navigate away from the current step (no active operation).
    var canNavigateBack: Bool {
        switch step {
        case .scanning, .preflighting, .rendering, .reorganizing:
            return false
        default:
            return true
        }
    }

    /// Jump to any workflow phase whose cached data is still intact.
    /// During active operations this is a no-op. Going back to `.select` resets state.
    func navigate(toPhase phase: WorkflowPhase) {
        guard canNavigateBack else { return }
        switch phase {
        case .select:
            reset()
        case .scan:
            guard !cards.isEmpty else { reset(); return }
            step = .scanResults
        case .preflight:
            guard preflightResult != nil else { return }
            step = .preflightResults
        case .render:
            guard renderResult != nil else { return }
            step = .renderComplete
        default:
            break
        }
    }

    /// Does this phase have cached data we can return to without re-running it?
    func isAccessible(_ phase: WorkflowPhase) -> Bool {
        switch phase {
        case .select: return true
        case .scan: return !cards.isEmpty
        case .preflight: return preflightResult != nil
        case .render: return renderResult != nil
        default: return false
        }
    }

    /// Convenience: navigate back to the step underlying a phase (used by breadcrumb).
    func navigate(to step: WorkflowStep) {
        guard canNavigateBack else { return }
        self.step = step
    }

    func reset() {
        step = .folderSelection
        selectedFolder = nil
        cards = []
        preflightResult = nil
        reorgPlan = nil
        reorgJobName = ""
        reorgProgress = 0
        reorgMessage = ""
        reorgResult = nil
        detectedReorgLog = nil
        renderProgress = 0
        renderMessage = ""
        renderTimelines = []
        renderJobs = []
        renderEtaSeconds = nil
        renderResult = nil
        outputMode = "sibling"
        customOutputPath = nil
        customOutputError = nil
        errorMessage = nil
    }
}
