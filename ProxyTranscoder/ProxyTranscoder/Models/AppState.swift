import Foundation
import Observation
import AppKit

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
    let durationSec: Double?
    /// "ok" (usable proxy), "bad" (same-name proxy that's unusable) or "missing".
    let proxyState: String?
    /// Why a "bad" proxy is unusable, e.g. "A001C003.mov has no movie index…".
    let proxyProblem: String?

    var id: String { path }

    enum CodingKeys: String, CodingKey {
        case filename, path, resolution, fps, codec
        case `extension` = "extension"
        case audioChannels = "audio_channels"
        case durationSec = "duration_sec"
        case proxyState = "proxy_state"
        case proxyProblem = "proxy_problem"
    }
}

struct CardInfo: Codable, Identifiable {
    let cardId: String
    let cardPath: String
    /// Stable assignment key (== card_path). Used to key user camera assignments.
    let source: String?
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
    /// Clips whose same-name proxy is unusable (replaced at render start).
    let proxyBadCount: Int?
    // Needs-review safety gate (Phase 5)
    let needsReview: Bool?
    let reviewReason: String?
    let suggestedLabel: String?
    let candidates: [CameraCandidate]?

    var id: String { "\(cameraType)_\(cardId)_\(cardPath)" }

    /// The stable key used when submitting a camera assignment for this card.
    var assignmentKey: String { source ?? cardPath }

    /// True when the engine flagged this card as needing an explicit camera assignment.
    var needsReviewFlag: Bool { needsReview ?? false }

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
        case source
        case cameraType = "camera_type"
        case cameraLabel = "camera_label"
        case clipCount = "clip_count"
        case alreadyProxied = "already_proxied"
        case proxiedCount = "proxied_count"
        case clips, detection, candidates
        case offloadIndex = "offload_index"
        case collisionWarning = "collision_warning"
        case proxyStatus = "proxy_status"
        case proxyFolder = "proxy_folder"
        case proxyBadCount = "proxy_bad_count"
        case needsReview = "needs_review"
        case reviewReason = "review_reason"
        case suggestedLabel = "suggested_label"
    }
}

/// A folder of camera-written proxies (e.g. Canon `*_CANON_Proxy.MP4`) the
/// scan recognized and left out — only camera originals are transcoded.
struct InCameraProxyFolder: Codable, Hashable {
    let folder: String
    let count: Int
    let reason: String
}

struct ScanResult: Codable {
    let cards: [CardInfo]
    /// Optional so an older bridge that doesn't send it still decodes.
    let inCameraProxies: [InCameraProxyFolder]?

    enum CodingKeys: String, CodingKey {
        case cards
        case inCameraProxies = "in_camera_proxies"
    }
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
    /// Clips without a usable proxy (what Render will do) / with one already.
    var clipsToRender: Int?
    var clipsProxied: Int?
    // These three depend on the output profile and are refreshed in place
    // (check_output_profile) when the user picks another one.
    var estimatedSizeGb: Double
    var spaceError: String?
    var profileCheck: ProfileCheck?
    let availableSizeGb: Double
    let cameraSummary: [String: Int]
    var cards: [CardInfo]
    let outputPath: String
    var skippedCards: [SkippedCardInfo]?

    enum CodingKeys: String, CodingKey {
        case passed, warnings, errors, cards
        case totalClips = "total_clips"
        case totalCards = "total_cards"
        case clipsToRender = "clips_to_render"
        case clipsProxied = "clips_proxied"
        case estimatedSizeGb = "estimated_size_gb"
        case spaceError = "space_error"
        case profileCheck = "profile_check"
        case availableSizeGb = "available_size_gb"
        case cameraSummary = "camera_summary"
        case outputPath = "output_path"
        case skippedCards = "skipped_cards"
    }

    /// Everything that blocks the render, including the profile-dependent
    /// disk-space and codec checks. Use this (not `passed`) after a profile
    /// change, since `passed` is from the original preflight.
    var blockingErrors: [String] {
        var all = errors
        if let spaceError { all.append(spaceError) }
        if let check = profileCheck, check.isError {
            all.append(check.message ?? "This Resolve can't render the chosen output profile.")
        }
        return all
    }

    var isReady: Bool { blockingErrors.isEmpty }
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
    /// Render settings Resolve refused for this job (it still rendered).
    let warnings: [String]?
    /// Clips whose proxy is missing or failed verification ("file: problem").
    let failedClips: [String]?

    var id: String { timelineName }

    enum CodingKeys: String, CodingKey {
        case timelineName = "timeline_name"
        case cardId = "card_id"
        case cameraLabel = "camera_label"
        case outputDir = "output_dir"
        case sourceClipCount = "source_clip_count"
        case outputClipCount = "output_clip_count"
        case success, error, warnings
        case failedClips = "failed_clips"
    }
}

struct RenderResult: Codable {
    let results: [RenderResultItem]
    let totalRendered: Int
    let totalFailed: Int
    let profileName: String?
    let profileSummary: String?
    /// Clips skipped because they already had a usable proxy (resume).
    let clipsAlreadyDone: Int?
    /// Unusable proxies deleted at render start so they could be re-rendered.
    let unusableRemoved: Int?

    enum CodingKeys: String, CodingKey {
        case results
        case totalRendered = "total_rendered"
        case totalFailed = "total_failed"
        case profileName = "profile_name"
        case profileSummary = "profile_summary"
        case clipsAlreadyDone = "clips_already_done"
        case unusableRemoved = "unusable_removed"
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

struct LogPathResponse: Codable {
    let path: String?
}

/// Reorganize destination layouts (`folder_template`).
enum ReorgFolderTemplate: String, CaseIterable, Identifiable {
    case standard
    case dateOnly = "date_only"
    case cameraFirst = "camera_first"

    var id: String { rawValue }

    var title: String {
        switch self {
        case .standard: return "Standard"
        case .dateOnly: return "Date Only"
        case .cameraFirst: return "Camera First"
        }
    }

    var pathHint: String {
        switch self {
        case .standard: return "Job / Date / Media / Camera / Card"
        case .dateOnly: return "Date / Media / Camera / Card"
        case .cameraFirst: return "Job / Camera / Date / Card"
        }
    }

    /// Date Only has no job folder wrapper.
    var usesJobName: Bool { self != .dateOnly }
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

/// A card the engine refused to auto-route (uncertain camera). The user must
/// assign a camera before it can be reorganized. (Phase 5)
struct ReorgNeedsReviewInfo: Codable, Identifiable {
    let cardId: String
    let cameraType: String
    let source: String
    let suggestedLabel: String
    let reviewReason: String
    let candidates: [CameraCandidate]
    let clipCount: Int

    var id: String { source }

    enum CodingKeys: String, CodingKey {
        case source
        case candidates
        case cardId = "card_id"
        case cameraType = "camera_type"
        case suggestedLabel = "suggested_label"
        case reviewReason = "review_reason"
        case clipCount = "clip_count"
    }
}

/// A destination collision blocked from execution (e.g. offload collision). The
/// user can confirm to keep the offloads separate (maps to confirm:true). (Phase 5)
struct ReorgBlockedInfo: Codable, Identifiable {
    let source: String
    let destination: String
    let mediaType: String
    let cameraModel: String
    let reel: String
    let date: String
    let reason: String

    var id: String { source }

    enum CodingKeys: String, CodingKey {
        case source, destination, reel, date, reason
        case mediaType = "media_type"
        case cameraModel = "camera_model"
    }
}

struct ReorgPlanResult: Codable {
    let jobName: String
    let rootPath: String
    let moves: [ReorgMoveInfo]
    let warnings: [String]
    let conflicts: [ReorgConflictInfo]?
    let needsReview: [ReorgNeedsReviewInfo]?
    let blocked: [ReorgBlockedInfo]?
    /// standard | date_only | camera_first (absent from older bridges).
    let folderTemplate: String?

    enum CodingKeys: String, CodingKey {
        case moves, warnings, conflicts, blocked
        case jobName = "job_name"
        case rootPath = "root_path"
        case needsReview = "needs_review"
        case folderTemplate = "folder_template"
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
    /// When true, the job name changed at execute time and the engine rebuilt a
    /// plan that still has needs_review/blocked items. The UI must re-present
    /// `plan` for review instead of treating this as success. (Phase 5)
    let replanRequired: Bool?
    let plan: ReorgPlanResult?

    enum CodingKeys: String, CodingKey {
        case success, errors, plan
        case movesCompleted = "moves_completed"
        case totalMoves = "total_moves"
        case logPath = "log_path"
        case replanRequired = "replan_required"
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
    /// In-camera proxy folders the last scan skipped (shown, never silent).
    var skippedInCameraProxies: [InCameraProxyFolder] = []

    var skippedInCameraProxyCount: Int {
        skippedInCameraProxies.reduce(0) { $0 + $1.count }
    }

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

    // Camera assignments (Phase 5): keyed by card source path → chosen model label.
    var cameraAssignments: [String: String] = [:]
    // Sources for which the user confirmed a blocked collision (maps to confirm:true).
    var confirmedSources: Set<String> = []
    /// Per-card / per-folder shoot-date overrides, keyed by source path → "YYYYMMDD".
    var reorgDateOverrides: [String: String] = [:]
    /// Reorganize destination layout: "standard", "date_only" or "camera_first".
    var reorgFolderTemplate: String = ReorgFolderTemplate.standard.rawValue

    // Card selection: which scanned cards preflight/render include (by source path).
    var selectedCardSources: Set<String> = [] {
        didSet {
            if selectedCardSources != oldValue { scheduleDestinationPreflightRefresh() }
        }
    }
    /// Render every clip of the selected cards, even ones with a usable proxy.
    var forceRerender: Bool = false {
        didSet {
            if forceRerender != oldValue { scheduleDestinationPreflightRefresh() }
        }
    }
    /// "new" (a fresh Resolve project per run) or "reuse" (one "Proxy Transcoder" project).
    var resolveProjectMode: String = "new"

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
    /// Inline message when a fast destination refresh fails (non-fatal).
    var refreshError: String?
    private var preflightRefreshTask: Task<Void, Never>?

    // Output profiles (render format / codec / bitrate). Built-ins + the
    // user's saved profiles; the selection is saved with them by the bridge.
    var outputProfiles: [OutputProfile] = []
    var selectedProfileID: String = OutputProfile.defaultID
    var profilesFilePath: String?
    var profileLoadWarnings: [String] = []
    var isCheckingProfile: Bool = false
    var showProfilesEditor: Bool = false
    // What this Resolve can render, for the profile editor (nil = not loaded).
    var renderOptions: [RenderFormatOption]?
    var renderOptionsError: String?
    var isLoadingRenderOptions: Bool = false

    var selectedProfile: OutputProfile? {
        outputProfiles.first { $0.id == selectedProfileID }
    }
    var builtinProfiles: [OutputProfile] { outputProfiles.filter(\.builtin) }
    var userProfiles: [OutputProfile] { outputProfiles.filter { !$0.builtin } }

    // Resolve connection
    var resolveConnected: Bool = false
    var resolveVersion: String?

    // Error
    var errorMessage: String?

    nonisolated let bridge = PythonBridge()
    private var resolveMonitorTask: Task<Void, Never>?

    init() {
        startResolveMonitor()
        Task { [weak self] in await self?.loadOutputProfiles() }
    }

    // MARK: - Card Selection

    func isCardSelected(_ card: CardInfo) -> Bool {
        selectedCardSources.contains(card.assignmentKey)
    }

    func toggleCardSelection(_ card: CardInfo) {
        if selectedCardSources.contains(card.assignmentKey) {
            selectedCardSources.remove(card.assignmentKey)
        } else {
            selectedCardSources.insert(card.assignmentKey)
        }
    }

    func selectAllCards() { selectedCardSources = Set(cards.map(\.assignmentKey)) }
    func deselectAllCards() { selectedCardSources = [] }

    var selectedCards: [CardInfo] { cards.filter { selectedCardSources.contains($0.assignmentKey) } }
    var selectedCardCount: Int { selectedCards.count }
    var selectedClipCount: Int { selectedCards.reduce(0) { $0 + $1.clipCount } }
    var allCardsSelected: Bool { !cards.isEmpty && selectedCardCount == cards.count }

    /// Param value for `selected_sources` (sorted for stable requests).
    private var selectedSourcesParam: [String] { selectedCardSources.sorted() }

    private func addSelectionParams(to params: inout [String: Any]) {
        params["selected_sources"] = selectedSourcesParam
        params["force_rerender"] = forceRerender
    }

    // MARK: - Bridge Log

    /// Reveal the bridge's debug log in Finder (or its folder when the log
    /// hasn't been written yet).
    func openBridgeLog() async {
        let fallback = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Logs/ProxyTranscoder/bridge.log").path
        var path = fallback
        if let response: LogPathResponse = try? await bridge.send(method: "get_log_path"),
           let reported = response.path, !reported.isEmpty {
            path = reported
        }
        let fm = FileManager.default
        if fm.fileExists(atPath: path) {
            NSWorkspace.shared.selectFile(path, inFileViewerRootedAtPath: "")
            return
        }
        let folder = (path as NSString).deletingLastPathComponent
        if fm.fileExists(atPath: folder) {
            NSWorkspace.shared.open(URL(fileURLWithPath: folder))
        } else {
            errorBanner = "The bridge log hasn't been created yet (\(path))."
        }
    }

    /// A transient, non-fatal message (e.g. the bridge log doesn't exist yet).
    var errorBanner: String?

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
            skippedInCameraProxies = result.inCameraProxies ?? []

            if result.cards.isEmpty {
                if skippedInCameraProxyCount > 0 {
                    errorMessage = "Only in-camera proxies were found in the selected folder "
                        + "(\(skippedInCameraProxyCount) files). Pick the folder with the camera originals."
                } else {
                    errorMessage = "No camera cards found in the selected folder."
                }
                step = .error
            } else {
                cards = result.cards
                // A new scan is a new job: every card selected, fresh options.
                // (The bridge resets its own selection / reorg state too.)
                resetJobOptions()
                selectedCardSources = Set(result.cards.map(\.assignmentKey))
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
            // Output routing — proxy STATUS detection must check the chosen
            // destination, so flow output_mode / output_base through. (Phase 5)
            params["output_mode"] = outputMode
            if outputMode == "custom_root", let customPath = customOutputPath {
                params["output_path"] = customPath
                params["output_base"] = customPath
            } else if let outputPath {
                params["output_path"] = outputPath
            }
            addProfileParam(to: &params)
            addSelectionParams(to: &params)
            params["assignments"] = buildAssignmentsParam() ?? []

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

    /// Fast refresh via `refresh_destination`: proxy folders, existing-proxy
    /// states, disk space, estimate and the codec check, computed from the
    /// scanned cards. No temp Resolve project, no media import.
    private func refreshPreflightForDestination() async {
        isRefreshingPreflight = true
        refreshError = nil
        defer { isRefreshingPreflight = false }
        do {
            var params: [String: Any] = [:]
            params["output_mode"] = outputMode
            if outputMode == "custom_root", let customPath = customOutputPath {
                params["output_path"] = customPath
                params["output_base"] = customPath
            } else if let outputPath = preflightResult?.outputPath {
                params["output_path"] = outputPath
            }
            addProfileParam(to: &params)
            addSelectionParams(to: &params)
            params["assignments"] = buildAssignmentsParam() ?? []
            let result: PreflightResult = try await bridge.send(method: "refresh_destination", params: params)
            if Task.isCancelled { return }
            preflightResult = result
            cards = result.cards
            validateCustomOutput()
        } catch {
            // Keep the existing preflight result; surface a lightweight
            // message the preflight screen shows inline.
            if !Task.isCancelled {
                refreshError = "Couldn't refresh the destination check: \(error.localizedDescription)"
            }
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
                params["output_base"] = customPath
            } else if let outputPath = preflightResult?.outputPath {
                params["output_path"] = outputPath
            }
            params["output_mode"] = outputMode
            addProfileParam(to: &params)
            addSelectionParams(to: &params)
            params["project_mode"] = resolveProjectMode
            // Rendering proxies in place is safe regardless of camera model, so
            // render is NOT gated on needs_review. But DO apply any assignments
            // the user made so proxies route to the corrected model folder.
            params["assignments"] = buildAssignmentsParam() ?? []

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
            params["assignments"] = buildAssignmentsParam() ?? []
            params["folder_template"] = reorgFolderTemplate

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

    /// Set when execute returns `replan_required` — the workflow re-presents the
    /// rebuilt plan for review instead of treating the response as success.
    var reorgNeedsReplan: Bool = false

    /// Set when the user jumps to the Organize phase from the breadcrumb before
    /// having organized — ScanResultsView observes this to open the reorg sheet.
    var requestReorganize: Bool = false

    func executeReorganize() async {
        guard canExecuteReorganize else { return }
        step = .reorganizing
        reorgProgress = 0
        reorgMessage = "Starting reorganization..."
        reorgResult = nil
        reorgNeedsReplan = false
        errorMessage = nil

        do {
            var params: [String: Any] = [:]
            if let folder = selectedFolder {
                params["path"] = folder.path
            }
            if !reorgJobName.isEmpty {
                params["job_name"] = reorgJobName
            }
            params["assignments"] = buildAssignmentsParam() ?? []
            params["folder_template"] = reorgFolderTemplate

            let result: ReorgExecuteResult = try await bridge.sendStreaming(
                method: "reorganize_execute",
                params: params
            ) { [weak self] update in
                self?.reorgProgress = update.pct
                self?.reorgMessage = update.message
            }

            // The job name changed and the rebuilt plan still has unresolved
            // items — re-present it for review rather than reporting success.
            if result.replanRequired == true, let plan = result.plan {
                reorgPlan = plan
                reorgJobName = plan.jobName
                reorgNeedsReplan = true
                reorgProgress = 0
                reorgMessage = ""
                step = .scanResults
                return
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

    // MARK: - Output Profiles

    private func addProfileParam(to params: inout [String: Any]) {
        if let profile = selectedProfile {
            params["output_profile"] = profile.bridgeObject()
        }
    }

    private func apply(_ response: OutputProfilesResponse) {
        outputProfiles = response.profiles
        selectedProfileID = response.selectedId
        profilesFilePath = response.path
        profileLoadWarnings = response.warnings
    }

    func loadOutputProfiles() async {
        do {
            let response: OutputProfilesResponse = try await bridge.send(method: "output_profiles")
            apply(response)
        } catch {
            profileLoadWarnings = ["Couldn't load output profiles: \(error.localizedDescription)"]
        }
    }

    /// Choose the profile renders use. Saved right away; at preflight the
    /// codec, size estimate and disk-space check are refreshed in place.
    func selectProfile(_ id: String) async {
        guard id != selectedProfileID, outputProfiles.contains(where: { $0.id == id }) else { return }
        selectedProfileID = id
        do {
            let response: OutputProfilesResponse = try await bridge.send(
                method: "save_output_profiles",
                params: ["profiles": userProfiles.map { $0.bridgeObject() }, "selected_id": id]
            )
            apply(response)
        } catch {
            profileLoadWarnings = ["Couldn't save the profile choice: \(error.localizedDescription)"]
        }
        await refreshProfileCheck()
    }

    /// Save the user's profiles and choose `selecting`. Throws the bridge's
    /// validation message so the editor can show it; nothing is saved then.
    func saveUserProfiles(_ profiles: [OutputProfile], selecting: String) async throws {
        let response: OutputProfilesResponse = try await bridge.send(
            method: "save_output_profiles",
            params: ["profiles": profiles.map { $0.bridgeObject() }, "selected_id": selecting]
        )
        apply(response)
        await refreshProfileCheck()
    }

    /// Ask Resolve which formats and codecs it can render (profile editor).
    func loadRenderOptions() async {
        guard !isLoadingRenderOptions else { return }
        isLoadingRenderOptions = true
        defer { isLoadingRenderOptions = false }
        do {
            let response: RenderOptionsResponse = try await bridge.send(method: "render_options")
            renderOptions = response.formats
            renderOptionsError = nil
        } catch {
            renderOptionsError = error.localizedDescription
        }
    }

    /// Re-check the selected profile against Resolve and redo the size estimate
    /// and disk-space check, without re-running preflight (which touches files).
    func refreshProfileCheck() async {
        guard step == .preflightResults, preflightResult != nil else { return }
        isCheckingProfile = true
        defer { isCheckingProfile = false }
        var params: [String: Any] = [:]
        addProfileParam(to: &params)
        do {
            let response: ProfileCheckResponse = try await bridge.send(
                method: "check_output_profile", params: params
            )
            preflightResult?.profileCheck = response.profileCheck
            preflightResult?.spaceError = response.spaceError
            if let estimate = response.estimatedSizeGb {
                preflightResult?.estimatedSizeGb = estimate
            }
            // Counts are re-detected for this profile's file names.
            if let toRender = response.clipsToRender { preflightResult?.clipsToRender = toRender }
            if let proxied = response.clipsProxied { preflightResult?.clipsProxied = proxied }
            if let skipped = response.skippedCards { preflightResult?.skippedCards = skipped }
            if let updated = response.cards {
                preflightResult?.cards = updated
                cards = updated
            }
            validateCustomOutput()
        } catch {
            preflightResult?.profileCheck = ProfileCheck(
                status: "error",
                message: "Couldn't check the output profile: \(error.localizedDescription)",
                profileId: selectedProfileID, profileName: selectedProfile?.name,
                formatLabel: nil, codecLabel: nil, fileExtension: nil, summary: nil
            )
        }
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
        guard preflightResult?.isReady == true, !isCheckingProfile else { return false }
        // Nothing left to render (with force_rerender on, refresh_destination
        // reports every selected clip here, so this opens up again).
        if preflightResult?.clipsToRender == 0 { return false }
        if selectedCardSources.isEmpty { return false }
        if isRefreshingPreflight { return false }
        if outputMode == "custom_root" {
            return customOutputPath != nil && customOutputError == nil
        }
        return true
    }

    // MARK: - Camera Assignments (Phase 5)

    /// needs_review cards from the current reorg plan that still lack an assignment.
    var unassignedReviewItems: [ReorgNeedsReviewInfo] {
        (reorgPlan?.needsReview ?? []).filter { item in
            (cameraAssignments[item.source]?.trimmingCharacters(in: .whitespaces).isEmpty ?? true)
        }
    }

    /// Count of needs_review cards still awaiting a camera assignment.
    var pendingReviewCount: Int { unassignedReviewItems.count }

    /// True when every needs_review card in the plan has an assignment. Blocked
    /// (collision) items do NOT block execution — the engine leaves them out of
    /// the executable moves (they stay where they are) until resolved.
    var canExecuteReorganize: Bool {
        guard reorgPlan != nil else { return false }
        return pendingReviewCount == 0
    }

    /// Cards flagged needs_review at scan time (used for the early badge in scan results).
    var needsReviewCardCount: Int {
        cards.filter { $0.needsReviewFlag }.count
    }

    /// Build the `assignments` JSON-RPC param from current user choices.
    /// Each entry: {source, camera_label?, date?, confirm?}. Returns nil when empty.
    func buildAssignmentsParam() -> [[String: Any]]? {
        var entries: [[String: Any]] = []
        // Union of all sources the user has touched (assigned, dated or confirmed).
        let sources = Set(cameraAssignments.keys)
            .union(confirmedSources)
            .union(reorgDateOverrides.keys)
        for source in sources.sorted() {
            var entry: [String: Any] = ["source": source]
            if let label = cameraAssignments[source]?.trimmingCharacters(in: .whitespaces),
               !label.isEmpty {
                entry["camera_label"] = label
            }
            if let date = reorgDateOverrides[source]?.trimmingCharacters(in: .whitespaces),
               !date.isEmpty {
                entry["date"] = date
            }
            if confirmedSources.contains(source) {
                entry["confirm"] = true
            }
            // Only include entries that carry an actual instruction.
            if entry["camera_label"] != nil || entry["date"] != nil || entry["confirm"] != nil {
                entries.append(entry)
            }
        }
        return entries.isEmpty ? nil : entries
    }

    /// Set (or clear, with "") the shoot-date override for a source.
    /// Accepts YYYYMMDD or YYYY-MM-DD; the engine validates the date.
    func setDateOverride(source: String, date: String) {
        let trimmed = date.trimmingCharacters(in: .whitespaces)
        if trimmed.isEmpty {
            reorgDateOverrides.removeValue(forKey: source)
        } else {
            reorgDateOverrides[source] = trimmed.replacingOccurrences(of: "-", with: "")
        }
    }

    /// True when the user labeled or dated this source.
    func hasOverride(source: String) -> Bool {
        !(cameraAssignments[source]?.isEmpty ?? true) || !(reorgDateOverrides[source]?.isEmpty ?? true)
    }

    /// Re-scan the organized root after a reorganize so the user lands on the
    /// moved cards, ready to transcode.
    func continueAfterReorganize() async {
        let root = reorgPlan?.rootPath ?? selectedFolder?.path
        guard let root else { return }
        let url = URL(fileURLWithPath: root)
        // Old assignments are keyed by pre-move paths; start the new job clean.
        cameraAssignments = [:]
        confirmedSources = []
        reorgDateOverrides = [:]
        reorgPlan = nil
        preflightResult = nil
        // reorgResult is kept so the Organize step stays "done" (and Undo
        // stays reachable from the breadcrumb).
        await scan(folder: url)
    }

    /// Record a camera assignment for a card source and rebuild the plan so the
    /// move list, collisions, and remaining needs_review reflect the choice.
    func assignCamera(source: String, label: String) {
        let trimmed = label.trimmingCharacters(in: .whitespaces)
        if trimmed.isEmpty {
            cameraAssignments.removeValue(forKey: source)
        } else {
            cameraAssignments[source] = trimmed
        }
    }

    /// Confirm a blocked collision item (keep offloads separate → confirm:true).
    func toggleConfirm(source: String) {
        if confirmedSources.contains(source) {
            confirmedSources.remove(source)
        } else {
            confirmedSources.insert(source)
        }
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
        case .organize:
            guard !cards.isEmpty else { return }
            if reorgResult != nil {
                step = .reorganizeComplete
            } else {
                // Not yet organized — return to scan results and ask it to open
                // the reorganize sheet (which builds the plan first).
                step = .scanResults
                requestReorganize = true
            }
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

    /// Can the user reach this phase right now (its prerequisites exist)?
    /// Drives breadcrumb clickability. Organize is reachable once cards exist,
    /// even before it has been run, since it is optional.
    func isAccessible(_ phase: WorkflowPhase) -> Bool {
        switch phase {
        case .select: return true
        case .scan: return !cards.isEmpty
        case .organize: return !cards.isEmpty
        case .preflight: return preflightResult != nil
        case .render: return renderResult != nil
        default: return false
        }
    }

    /// Has this phase's work actually been completed? Distinct from
    /// `isAccessible`: the optional Organize phase is reachable after a scan but
    /// only "completed" once a reorganization has run.
    func isCompleted(_ phase: WorkflowPhase) -> Bool {
        switch phase {
        case .select: return selectedFolder != nil || !cards.isEmpty
        case .scan: return !cards.isEmpty
        case .organize: return reorgResult != nil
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

    /// Per-job options that a new scan or a reset clears.
    private func resetJobOptions() {
        forceRerender = false
        resolveProjectMode = "new"
        reorgFolderTemplate = ReorgFolderTemplate.standard.rawValue
        reorgDateOverrides = [:]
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
        reorgNeedsReplan = false
        requestReorganize = false
        detectedReorgLog = nil
        cameraAssignments = [:]
        confirmedSources = []
        resetJobOptions()
        selectedCardSources = []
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
