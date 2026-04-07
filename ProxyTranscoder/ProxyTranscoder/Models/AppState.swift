import Foundation
import Observation

enum WorkflowStep: Equatable {
    case folderSelection
    case scanning
    case scanResults
    case preflighting
    case preflightResults
    case rendering
    case renderComplete
    case error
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

    var id: String { "\(cameraType)_\(cardId)" }

    enum CodingKeys: String, CodingKey {
        case cardId = "card_id"
        case cardPath = "card_path"
        case cameraType = "camera_type"
        case cameraLabel = "camera_label"
        case clipCount = "clip_count"
        case alreadyProxied = "already_proxied"
        case proxiedCount = "proxied_count"
        case clips
    }
}

struct ScanResult: Codable {
    let cards: [CardInfo]
}

// MARK: - Preflight Models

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

    enum CodingKeys: String, CodingKey {
        case passed, warnings, errors, cards
        case totalClips = "total_clips"
        case totalCards = "total_cards"
        case estimatedSizeGb = "estimated_size_gb"
        case availableSizeGb = "available_size_gb"
        case cameraSummary = "camera_summary"
        case outputPath = "output_path"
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

    func startRender() async {
        step = .rendering
        renderProgress = 0
        renderMessage = "Starting render..."
        renderResult = nil
        errorMessage = nil

        do {
            var params: [String: Any] = [:]
            if let outputPath = preflightResult?.outputPath {
                params["output_path"] = outputPath
            }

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

    func cancelRender() async {
        do {
            let _: CancelResponse = try await bridge.send(method: "cancel")
        } catch {
            // Best effort
        }
        renderMessage = "Cancelling..."
    }

    func reset() {
        step = .folderSelection
        selectedFolder = nil
        cards = []
        preflightResult = nil
        renderProgress = 0
        renderMessage = ""
        renderTimelines = []
        renderJobs = []
        renderEtaSeconds = nil
        renderResult = nil
        errorMessage = nil
    }
}
