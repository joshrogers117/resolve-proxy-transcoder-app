import Foundation
import Observation
import AppKit

/// The app is one compact utility window. There is no wizard: dropping a
/// folder scans it and lands on `.ready`, where cards, output profile,
/// destination and Start all live together. Preflight runs automatically in
/// the background (`refresh_destination` locally, then Resolve's clip read).
enum WorkflowStep: Equatable {
    /// No folder loaded: drop zone, recent folders, current preset.
    case idle
    case scanning
    /// Folder loaded: the main utility view.
    case ready
    case reorganizing
    case reorganizeComplete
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
    /// A finished proxy in the custom destination that belongs to another
    /// shoot's clip (wrong length / rate / age). Never deleted or rendered over
    /// unless the user forces a re-render.
    let proxyConflict: Bool?

    var id: String { path }

    enum CodingKeys: String, CodingKey {
        case filename, path, resolution, fps, codec
        case `extension` = "extension"
        case audioChannels = "audio_channels"
        case durationSec = "duration_sec"
        case proxyState = "proxy_state"
        case proxyProblem = "proxy_problem"
        case proxyConflict = "proxy_conflict"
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
    /// Of those, finished proxies that belong to another clip (custom root).
    let proxyConflictCount: Int?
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
        case proxyConflictCount = "proxy_conflict_count"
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
    /// The user stopped the render (always sent by the bridge; nil = older bridge).
    let cancelled: Bool?

    enum CodingKeys: String, CodingKey {
        case results, cancelled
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

/// A card whose clip-filename date is far from its dated ancestor folder —
/// typically a camera that booted with a reset clock (Venice 2 → 2022-01-01).
/// Advisory: the clip date still routes the card until the user sets a date.
struct ReorgDateWarning: Codable, Identifiable, Hashable {
    let source: String
    let cardId: String
    let cameraLabel: String
    let detectedDate: String
    let suggestedDate: String
    let reason: String

    var id: String { "\(source)#\(cardId)" }

    enum CodingKeys: String, CodingKey {
        case source, reason
        case cardId = "card_id"
        case cameraLabel = "camera_label"
        case detectedDate = "detected_date"
        case suggestedDate = "suggested_date"
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        source = try c.decode(String.self, forKey: .source)
        cardId = try c.decodeIfPresent(String.self, forKey: .cardId) ?? ""
        cameraLabel = try c.decodeIfPresent(String.self, forKey: .cameraLabel) ?? ""
        detectedDate = try c.decodeIfPresent(String.self, forKey: .detectedDate) ?? ""
        suggestedDate = try c.decodeIfPresent(String.self, forKey: .suggestedDate) ?? ""
        reason = try c.decodeIfPresent(String.self, forKey: .reason) ?? ""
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
    /// Camera clock-reset suspects (absent from older bridges → []).
    let dateWarnings: [ReorgDateWarning]
    /// Folders already at their planned destination (no move needed).
    let alreadyOrganizedCount: Int

    enum CodingKeys: String, CodingKey {
        case moves, warnings, conflicts, blocked
        case jobName = "job_name"
        case rootPath = "root_path"
        case needsReview = "needs_review"
        case folderTemplate = "folder_template"
        case dateWarnings = "date_warnings"
        case alreadyOrganizedCount = "already_organized_count"
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        jobName = try c.decode(String.self, forKey: .jobName)
        rootPath = try c.decode(String.self, forKey: .rootPath)
        moves = try c.decode([ReorgMoveInfo].self, forKey: .moves)
        warnings = try c.decodeIfPresent([String].self, forKey: .warnings) ?? []
        conflicts = try c.decodeIfPresent([ReorgConflictInfo].self, forKey: .conflicts)
        needsReview = try c.decodeIfPresent([ReorgNeedsReviewInfo].self, forKey: .needsReview)
        blocked = try c.decodeIfPresent([ReorgBlockedInfo].self, forKey: .blocked)
        folderTemplate = try c.decodeIfPresent(String.self, forKey: .folderTemplate)
        dateWarnings = try c.decodeIfPresent([ReorgDateWarning].self, forKey: .dateWarnings) ?? []
        alreadyOrganizedCount = try c.decodeIfPresent(Int.self, forKey: .alreadyOrganizedCount) ?? 0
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
    /// Undo only: the user stopped it before every folder moved back.
    let cancelled: Bool?

    enum CodingKeys: String, CodingKey {
        case success, errors, plan, cancelled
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
    var step: WorkflowStep = .idle
    /// The loaded folder. Only changes once a scan of a new folder succeeds,
    /// so a failed scan leaves the previous folder (and the bridge's cards)
    /// intact for "Back to Folder".
    var selectedFolder: URL?
    /// Name of the folder being scanned right now (ScanningView).
    var scanningFolderName: String?

    /// Snapshot / SwiftUI-preview mode: never spawns the Python bridge, never
    /// starts the Resolve monitor or any background task.
    let previewMode: Bool

    // Scan
    var cards: [CardInfo] = []
    /// In-camera proxy folders the last scan skipped (shown, never silent).
    var skippedInCameraProxies: [InCameraProxyFolder] = []

    var skippedInCameraProxyCount: Int {
        skippedInCameraProxies.reduce(0) { $0 + $1.count }
    }

    /// Last few scanned folders (most recent first), persisted.
    var recentFolders: [String] = [] {
        didSet {
            if recentFolders != oldValue { refreshRecentFolderAvailability() }
        }
    }
    /// Whether each recent folder exists, checked off the main thread
    /// (an unplugged drive can stall a fileExists call). Missing entries
    /// read as available until the first check lands.
    var recentFolderAvailability: [String: Bool] = [:]
    @ObservationIgnored private var recentAvailabilityGeneration = 0
    @ObservationIgnored private var appObservers: [NSObjectProtocol] = []
    private static let recentFoldersKey = "recentFolders"
    private static let projectModeKey = "resolveProjectMode"
    private static let emotionStudiosModeKey = "emotionStudiosMode"
    private static let lastCustomOutputDirKey = "lastCustomOutputDir"
    private static let maxRecentFolders = 5

    /// Bumped on every scan / reset so a slow background result (Resolve
    /// preflight, destination refresh) from an older folder is dropped.
    private var scanGeneration = 0
    /// Bumped before every preflight / refresh_destination request; only the
    /// newest response is applied, so an out-of-order reply never wins.
    @ObservationIgnored private var preflightRequestSeq = 0

    // Preflight (automatic, in the background)
    var preflightResult: PreflightResult?
    /// Resolve is reading clip metadata (fps, size, camera model) right now.
    var isSyncingResolve: Bool = false
    /// Resolve's clip read finished for the current scan.
    var resolveSynced: Bool = false
    /// Non-fatal: why the background Resolve read failed (shown inline).
    var resolveSyncError: String?

    // Render
    var renderProgress: Int = 0
    var renderMessage: String = ""
    var renderTimelines: [TimelineInfo] = []
    var renderJobs: [JobProgress] = []
    var renderEtaSeconds: Int?
    var renderResult: RenderResult?
    /// The user pressed Cancel during this render (instant feedback; the
    /// bridge's `cancelled` flag confirms it in the result).
    var userRequestedCancel: Bool = false

    /// The last render was stopped by the user.
    var renderWasCancelled: Bool {
        renderResult?.cancelled == true || (userRequestedCancel && renderResult != nil)
    }

    // Reorganize
    var reorgPlan: ReorgPlanResult?
    var reorgJobName: String = ""
    var reorgProgress: Int = 0
    var reorgMessage: String = ""
    var reorgResult: ReorgExecuteResult?
    var detectedReorgLog: ReorgLogInfo?
    /// The streaming reorganize operation is an undo (progress / result titles).
    var isUndoingReorg: Bool = false
    /// Cancel was pressed during a reorganize / undo (stops between moves).
    var reorgCancelRequested: Bool = false
    /// The Organize sheet is open (or should open, e.g. after a replan).
    var showReorganize: Bool = false
    /// The reorganize plan is being built for the sheet.
    var isBuildingReorgPlan: Bool = false
    /// Bumped before every plan request (and when a plan arrives another
    /// way); a response whose generation is no longer current is dropped, so
    /// an older, slower request can never overwrite a newer plan.
    var reorgPlanGeneration: Int = 0
    /// Plan requests still waiting on the bridge (isBuildingReorgPlan stays
    /// true until the last one returns).
    @ObservationIgnored private var reorgPlanBuildsInFlight: Int = 0

    // Camera assignments (Phase 5): keyed by card source path → chosen model label.
    var cameraAssignments: [String: String] = [:] {
        didSet {
            if cameraAssignments != oldValue { scheduleDestinationPreflightRefresh() }
        }
    }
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
    /// "reuse" (one "Proxy Transcoder" project, the default) or "new"
    /// (a fresh Resolve project per run). Remembered between launches.
    var resolveProjectMode: String = "reuse" {
        didSet {
            if !previewMode, resolveProjectMode != oldValue {
                UserDefaults.standard.set(resolveProjectMode, forKey: Self.projectModeKey)
            }
        }
    }

    // Output routing
    var outputMode: String = "sibling" {  // "sibling" or "custom_root"
        didSet {
            guard outputMode != oldValue else { return }
            validateCustomOutput()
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
    /// A custom-destination check is running off the main thread; Start
    /// stays disabled until it lands.
    var isValidatingCustomOutput: Bool = false
    @ObservationIgnored private var customOutputValidationGeneration = 0
    /// Dedicated serial queues for blocking filesystem syscalls so a hung
    /// network mount or sleeping drive can never starve Swift's cooperative pool.
    @ObservationIgnored private let recentAvailabilityQueue = DispatchQueue(
        label: "com.proxytranscoder.recent-availability", qos: .utility
    )
    @ObservationIgnored private var recentAvailabilityInFlight = false
    @ObservationIgnored private var recentAvailabilityDirty = false
    @ObservationIgnored private let customOutputValidationQueue = DispatchQueue(
        label: "com.proxytranscoder.custom-output-validation", qos: .userInitiated
    )
    @ObservationIgnored private var customOutputValidationInFlight = false
    @ObservationIgnored private var customOutputValidationDirty = false
    @ObservationIgnored private var customOutputValidationWaiters: [CheckedContinuation<Void, Never>] = []
    /// Paths whose write test passed recently (path → when), so profile
    /// switches and card toggles don't create/delete a probe file on an
    /// external drive every time.
    @ObservationIgnored private var customOutputWritableAt: [String: Date] = [:]
    private static let writableCacheSeconds: TimeInterval = 10
    var isRefreshingPreflight: Bool = false
    @ObservationIgnored private var preflightRefreshesInFlight = 0
    /// Inline message when a fast destination refresh fails (non-fatal).
    var refreshError: String?
    private var preflightRefreshTask: Task<Void, Never>?

    // Output profiles (render format / codec / bitrate). Built-ins + the
    // user's saved profiles; the selection is saved with them by the bridge.
    var outputProfiles: [OutputProfile] = []
    var selectedProfileID: String = OutputProfile.defaultID
    private(set) var emotionStudiosMode = false
    var profilesFilePath: String?
    var profileLoadWarnings: [String] = []
    var isCheckingProfile: Bool = false
    var showProfilesEditor: Bool = false
    // What this Resolve can render, for the profile editor (nil = not loaded).
    var renderOptions: [RenderFormatOption]?
    var renderOptionsError: String?
    var isLoadingRenderOptions: Bool = false

    private var activeProfileID: String {
        emotionStudiosMode ? OutputProfile.emotionStudiosID : selectedProfileID
    }
    var selectedProfile: OutputProfile? { outputProfiles.first { $0.id == activeProfileID } }
    var builtinProfiles: [OutputProfile] {
        outputProfiles.filter { $0.builtin && $0.id != OutputProfile.emotionStudiosID }
    }
    var userProfiles: [OutputProfile] { outputProfiles.filter { !$0.builtin } }

    // Resolve connection
    var resolveConnected: Bool = false {
        didSet {
            // Resolve was opened while a folder is loaded: read its clips now.
            if resolveConnected, !oldValue {
                startResolveSyncIfNeeded()
                prefetchRenderOptionsIfNeeded()
                // Already synced: re-run just the codec check so a status
                // dropped to "unverified" on disconnect turns ready again.
                if step == .ready, resolveSynced, let pf = preflightResult,
                   pf.profileCheck?.status != "ok" {
                    Task { [weak self] in await self?.refreshProfileCheck() }
                }
            } else if !resolveConnected, oldValue {
                // A codec check from a Resolve that has since quit no longer
                // proves anything: drop "ready" back to "unverified".
                if preflightResult?.profileCheck?.status == "ok" {
                    preflightResult?.profileCheck?.status = "unverified"
                }
            }
        }
    }
    var resolveVersion: String?

    // Error
    var errorMessage: String?
    /// The error screen is the friendly "no camera cards here" case.
    var errorIsEmptyFolder: Bool = false

    nonisolated let bridge = PythonBridge()
    private var resolveMonitorTask: Task<Void, Never>?

    init(previewMode: Bool = false) {
        self.previewMode = previewMode
        guard !previewMode else { return }
        let defaults = UserDefaults.standard
        recentFolders = defaults.stringArray(forKey: Self.recentFoldersKey) ?? []
        emotionStudiosMode = defaults.bool(forKey: Self.emotionStudiosModeKey)
        if let mode = defaults.string(forKey: Self.projectModeKey), mode == "new" || mode == "reuse" {
            resolveProjectMode = mode
        }
        startResolveMonitor()
        Task { [weak self] in await self?.loadOutputProfiles() }
        observeAppActivation()
        refreshRecentFolderAvailability()
    }

    /// Re-check recent folders when the app comes forward or a drive is
    /// mounted / unmounted. (AppState lives as long as the app, so the
    /// observers are never removed.)
    private func observeAppActivation() {
        let refresh: @Sendable (Notification) -> Void = { [weak self] _ in
            Task { @MainActor in self?.refreshRecentFolderAvailability() }
        }
        appObservers.append(NotificationCenter.default.addObserver(
            forName: NSApplication.didBecomeActiveNotification, object: nil,
            queue: .main, using: refresh))
        let workspaceCenter = NSWorkspace.shared.notificationCenter
        for name in [NSWorkspace.didMountNotification, NSWorkspace.didUnmountNotification] {
            appObservers.append(workspaceCenter.addObserver(
                forName: name, object: nil, queue: .main, using: refresh))
        }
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
    var totalClipCount: Int { cards.reduce(0) { $0 + $1.clipCount } }
    var allCardsSelected: Bool { !cards.isEmpty && selectedCardCount == cards.count }

    /// Param value for `selected_sources` (sorted for stable requests).
    private var selectedSourcesParam: [String] { selectedCardSources.sorted() }

    private func addSelectionParams(to params: inout [String: Any]) {
        params["selected_sources"] = selectedSourcesParam
        params["force_rerender"] = forceRerender
    }

    /// output_mode / output_path / output_base for preflight, refresh and render.
    private func addDestinationParams(to params: inout [String: Any]) {
        params["output_mode"] = outputMode
        // Sibling mode derives every proxy folder from the cards; a stale
        // output_path from an earlier custom destination must never leak in.
        if outputMode == "custom_root", let customPath = customOutputPath {
            params["output_path"] = customPath
            params["output_base"] = customPath
        }
    }

    // MARK: - Recent Folders

    private func rememberRecentFolder(_ url: URL) {
        guard !previewMode else { return }
        var list = recentFolders.filter { $0 != url.path }
        list.insert(url.path, at: 0)
        recentFolders = Array(list.prefix(Self.maxRecentFolders))
        UserDefaults.standard.set(recentFolders, forKey: Self.recentFoldersKey)
    }

    /// Whether a recent folder is reachable (true until checked, and always
    /// in preview mode). Reads cached state only, never the disk.
    func isRecentFolderAvailable(_ path: String) -> Bool {
        previewMode || recentFolderAvailability[path] ?? true
    }

    /// Check which recent folders exist, single-flight on a dedicated serial
    /// queue so a stalled network/external mount can never pin Swift's
    /// cooperative concurrency pool.
    func refreshRecentFolderAvailability() {
        guard !previewMode else { return }
        if recentAvailabilityInFlight {
            recentAvailabilityDirty = true
            return
        }
        recentAvailabilityInFlight = true
        recentAvailabilityDirty = false
        recentAvailabilityGeneration += 1
        let generation = recentAvailabilityGeneration
        let paths = recentFolders
        recentAvailabilityQueue.async { [weak self] in
            let fm = FileManager()
            var out: [String: Bool] = [:]
            for path in paths { out[path] = fm.fileExists(atPath: path) }
            Task { @MainActor [weak self] in
                guard let self else { return }
                self.recentAvailabilityInFlight = false
                if generation == self.recentAvailabilityGeneration,
                   self.recentFolderAvailability != out {
                    self.recentFolderAvailability = out
                }
                if self.recentAvailabilityDirty {
                    self.recentAvailabilityDirty = false
                    self.refreshRecentFolderAvailability()
                }
            }
        }
    }

    func removeRecentFolder(_ path: String) {
        recentFolders.removeAll { $0 == path }
        if !previewMode {
            UserDefaults.standard.set(recentFolders, forKey: Self.recentFoldersKey)
        }
    }

    /// Show an open panel and scan the chosen folder right away.
    func chooseFolderAndScan() {
        guard canChangeFolder else { return }
        let panel = NSOpenPanel()
        panel.title = "Choose a Shoot Folder or Camera Card"
        panel.prompt = "Scan"
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.allowsMultipleSelection = false
        panel.canCreateDirectories = false
        if panel.runModal() == .OK, let url = panel.url {
            Task { await scan(folder: url) }
        }
    }

    /// No scan, render or reorganize in progress.
    var canChangeFolder: Bool {
        // A sheet with unsaved work (Organize, Profiles) stays in charge.
        if showReorganize || showProfilesEditor { return false }
        switch step {
        case .scanning, .rendering, .reorganizing: return false
        default: return true
        }
    }

    // MARK: - Bridge Log

    /// Reveal the bridge's debug log in Finder (or its folder when the log
    /// hasn't been written yet).
    func openBridgeLog() async {
        let fallback = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Logs/ProxyTranscoder/bridge.log").path
        var path = fallback
        if !previewMode,
           let response: LogPathResponse = try? await bridge.send(method: "get_log_path"),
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
        guard !previewMode else { return }
        resolveMonitorTask?.cancel()
        resolveMonitorTask = Task { [weak self] in
            while !Task.isCancelled {
                guard let self else { return }
                // Skip while rendering, and while Resolve's clip read holds
                // the bridge (check_resolve would only queue behind it).
                if step != .rendering, !isSyncingResolve {
                    await checkResolveConnection()
                }
                try? await Task.sleep(for: .seconds(5))
            }
        }
    }

    private func checkResolveConnection() async {
        do {
            let status: ResolveStatus = try await bridge.send(method: "check_resolve")
            resolveVersion = status.version
            resolveConnected = status.connected
        } catch BridgeError.timeout {
            // The bridge is busy (or stuck): a slow answer isn't proof that
            // Resolve quit, so keep the last known state.
        } catch {
            resolveConnected = false
            resolveVersion = nil
        }
    }

    /// Launch DaVinci Resolve (the toolbar pill when it isn't running).
    func launchResolve() {
        guard !previewMode else { return }
        let ws = NSWorkspace.shared
        let candidates = ["com.blackmagic-design.DaVinciResolve",
                          "com.blackmagic-design.DaVinciResolveStudio"]
        var appURL = candidates.lazy.compactMap { ws.urlForApplication(withBundleIdentifier: $0) }.first
        if appURL == nil {
            let path = "/Applications/DaVinci Resolve/DaVinci Resolve.app"
            if FileManager.default.fileExists(atPath: path) { appURL = URL(fileURLWithPath: path) }
        }
        guard let appURL else {
            errorBanner = "DaVinci Resolve Studio isn't installed in /Applications. Install it, then open it to read clips and render."
            return
        }
        ws.openApplication(at: appURL, configuration: NSWorkspace.OpenConfiguration()) { [weak self] _, error in
            guard let error else { return }
            Task { @MainActor [weak self] in
                self?.errorBanner = "Couldn't open DaVinci Resolve: \(error.localizedDescription)"
            }
        }
    }

    // MARK: - Scan

    /// Scan a folder and land on the main utility view. Preflight follows
    /// automatically: a local destination refresh right away, then Resolve's
    /// clip read in the background when Resolve is running.
    func scan(folder: URL) async {
        guard !previewMode, canChangeFolder else { return }
        scanGeneration += 1
        // selectedFolder is NOT changed until the scan succeeds: if it fails,
        // the previous folder (still held by the bridge) stays loaded.
        scanningFolderName = folder.lastPathComponent
        step = .scanning
        errorMessage = nil
        errorIsEmptyFolder = false
        preflightRefreshTask?.cancel()
        // The bumped generation stops an older Resolve read from clearing
        // these itself, so clear them here (never left stuck on).
        isSyncingResolve = false
        defer { scanningFolderName = nil }

        do {
            let result: ScanResult = try await bridge.send(method: "scan", params: ["path": folder.path])
            rememberRecentFolder(folder)

            if result.cards.isEmpty {
                // The bridge already dropped its card list for the old folder,
                // so there is nothing to go "back" to: start clean.
                resetJobState()
                cards = []
                selectedCardSources = []
                selectedFolder = nil
                skippedInCameraProxies = result.inCameraProxies ?? []
                errorIsEmptyFolder = true
                if skippedInCameraProxyCount > 0 {
                    errorMessage = "Only in-camera proxies were found in “\(folder.lastPathComponent)” "
                        + "(\(skippedInCameraProxyCount) files). Pick the folder with the camera originals."
                } else {
                    errorMessage = "No camera cards were found in “\(folder.lastPathComponent)”. "
                        + "Pick the shoot folder, an offload folder or a camera card."
                }
                step = .error
                return
            }

            // A new scan is a new job: fresh per-job state, every card
            // selected. Send the session's destination to the bridge again
            // when preflight runs for this folder.
            resetJobState()
            selectedFolder = folder
            skippedInCameraProxies = result.inCameraProxies ?? []
            cards = result.cards
            selectedCardSources = Set(result.cards.map(\.assignmentKey))
            step = .ready

            // The undo-log lookup and the automatic preflight (instant local
            // numbers) run side by side; neither holds up the card list.
            let generation = scanGeneration
            async let reorgLog: Void = detectReorgLog(generation: generation)
            await refreshPreflightForDestination()
            await reorgLog
            // ...then Resolve's metadata read, without blocking the UI.
            startResolveSyncIfNeeded()
        } catch {
            // The bridge still holds the previous folder's cards (a scan that
            // throws changes nothing there), so selectedFolder / cards stay
            // as they were and "Back to Folder" returns to them intact.
            errorMessage = "Couldn't scan “\(folder.lastPathComponent)”: \(error.localizedDescription)"
            step = .error
        }
    }

    /// Rescan the loaded folder (e.g. after media changed on disk).
    func rescan() async {
        guard let folder = selectedFolder else { return }
        await scan(folder: folder)
    }

    // MARK: - Automatic Preflight

    /// Kick off the Resolve clip read when a folder is loaded, Resolve is
    /// running, and it hasn't run for this scan yet. Non-blocking.
    func startResolveSyncIfNeeded() {
        guard !previewMode, step == .ready, resolveConnected,
              !resolveSynced, !isSyncingResolve, !cards.isEmpty else { return }
        Task { [weak self] in await self?.syncResolveMetadata() }
    }

    /// Resolve preflight in the background: reads every clip's real frame
    /// rate, size and camera model (refining card labels), then the proxy,
    /// disk-space and codec checks. The window stays fully interactive.
    func syncResolveMetadata() async {
        guard !previewMode, !cards.isEmpty else { return }
        let generation = scanGeneration
        isSyncingResolve = true
        resolveSyncError = nil
        defer { if generation == scanGeneration { isSyncingResolve = false } }

        var params: [String: Any] = [:]
        addDestinationParams(to: &params)
        addProfileParam(to: &params)
        addSelectionParams(to: &params)
        params["assignments"] = buildAssignmentsParam() ?? []
        preflightRequestSeq += 1
        let seq = preflightRequestSeq

        do {
            let result: PreflightResult = try await bridge.send(method: "preflight", params: params)
            guard generation == scanGeneration else { return }
            resolveSynced = true
            // Rendering / reorganizing moved on; the next refresh catches up.
            guard step == .ready else { return }
            // A newer refresh was sent meanwhile: it ran after this preflight
            // in the bridge, so its (Resolve-refined) answer is the one to keep.
            guard seq == preflightRequestSeq else { return }
            preflightResult = result
            cards = result.cards
            validateCustomOutput()
            // Anything the user changed while Resolve was reading.
            scheduleDestinationPreflightRefresh()
        } catch {
            guard generation == scanGeneration else { return }
            resolveSyncError = "Couldn't read clips in Resolve: \(error.localizedDescription)"
        }
    }

    /// Re-run the fast destination check after the destination, selection,
    /// assignments or force-rerender changes. Debounced; doesn't change `step`.
    func scheduleDestinationPreflightRefresh() {
        guard !previewMode, step == .ready, !cards.isEmpty else { return }
        if outputMode == "custom_root" && customOutputPath == nil { return }
        preflightRefreshTask?.cancel()
        preflightRefreshTask = Task { [weak self] in
            try? await Task.sleep(nanoseconds: 75_000_000)  // 75ms debounce
            if Task.isCancelled { return }
            await self?.refreshPreflightForDestination()
        }
    }

    /// Fast refresh via `refresh_destination`: proxy folders, existing-proxy
    /// states, disk space, estimate and the codec check, computed from the
    /// scanned cards. No temp Resolve project, no media import.
    func refreshPreflightForDestination() async {
        guard !previewMode, !cards.isEmpty else { return }
        if outputMode == "custom_root" && customOutputPath == nil { return }
        let generation = scanGeneration
        preflightRefreshesInFlight += 1
        isRefreshingPreflight = true
        refreshError = nil
        defer {
            preflightRefreshesInFlight = max(0, preflightRefreshesInFlight - 1)
            isRefreshingPreflight = preflightRefreshesInFlight > 0
        }
        preflightRequestSeq += 1
        let seq = preflightRequestSeq
        do {
            var params: [String: Any] = [:]
            addDestinationParams(to: &params)
            addProfileParam(to: &params)
            addSelectionParams(to: &params)
            params["assignments"] = buildAssignmentsParam() ?? []
            let result: PreflightResult = try await bridge.send(method: "refresh_destination", params: params)
            if Task.isCancelled || generation != scanGeneration || seq != preflightRequestSeq { return }
            preflightResult = result
            cards = result.cards
            validateCustomOutput()
        } catch {
            // A stale (e.g. timed-out) refresh must not overwrite a newer one.
            if !Task.isCancelled, generation == scanGeneration, seq == preflightRequestSeq {
                refreshError = "Couldn't check the destination: \(error.localizedDescription)"
            }
        }
    }

    // MARK: - Render

    func startRender() async {
        guard !previewMode, canStartRender else { return }
        step = .rendering
        userRequestedCancel = false
        renderProgress = 0
        renderMessage = isSyncingResolve ? "Waiting for Resolve to finish reading clips…" : "Starting render…"
        renderTimelines = []
        renderJobs = []
        renderEtaSeconds = nil
        renderResult = nil
        errorMessage = nil

        do {
            var params: [String: Any] = [:]
            addDestinationParams(to: &params)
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
                guard let self else { return }
                self.renderProgress = update.pct
                // Keep "Cancelling…" up once the user asked to stop.
                if !self.userRequestedCancel { self.renderMessage = update.message }
                if let timelines = update.timelines {
                    self.renderTimelines = timelines
                }
                if let jobs = update.jobs {
                    self.renderJobs = jobs
                }
                // Keep the last real ETA through ticks that don't carry one.
                if let eta = update.etaSeconds, eta > 0 {
                    self.renderEtaSeconds = eta
                } else if update.pct >= 100 {
                    self.renderEtaSeconds = nil
                }
            }

            renderResult = result
            let cancelled = result.cancelled == true || userRequestedCancel
            if !cancelled { renderProgress = 100 }
            renderMessage = cancelled ? "Render cancelled" : "Render complete"
            step = .renderComplete
        } catch {
            errorMessage = error.localizedDescription
            step = .error
        }
    }

    /// Back to the loaded folder after a render ("Done"): the scan is kept
    /// and the destination re-checked, so finished cards show as proxied.
    func returnToReady() async {
        guard !cards.isEmpty else { reset(); return }
        forceRerender = false
        renderProgress = 0
        renderMessage = ""
        renderJobs = []
        renderTimelines = []
        renderEtaSeconds = nil
        step = .ready
        await refreshPreflightForDestination()
        startResolveSyncIfNeeded()
    }

    /// Render again: only clips without a verified proxy are rendered, so
    /// this retries exactly the failed ones.
    func retryFailed() async {
        guard step == .renderComplete else { return }
        let generation = scanGeneration
        let destination = customOutputPath
        let mode = outputMode
        let profileID = activeProfileID
        let selection = selectedCardSources
        step = .ready
        // Retry / Resume renders only unfinished clips, as the button says.
        forceRerender = false
        // Its didSet queued a debounced refresh; the one below replaces it
        // (it must not fire once the render has started).
        preflightRefreshTask?.cancel()
        await refreshPreflightForDestination()
        if isValidatingCustomOutput {
            await withCheckedContinuation { customOutputValidationWaiters.append($0) }
        }
        guard generation == scanGeneration, mode == outputMode,
              destination == customOutputPath, profileID == activeProfileID,
              selection == selectedCardSources else { return }
        await startRender()
    }

    func cancelRender() async {
        guard !previewMode, step == .rendering, !userRequestedCancel else { return }
        // Instant feedback: the button disables and the message changes now,
        // not when Resolve finally stops.
        userRequestedCancel = true
        renderMessage = "Cancelling…"
        do {
            let _: CancelResponse = try await bridge.send(method: "cancel")
        } catch {
            // Best effort
        }
    }

    /// Stop an in-flight reorganize / undo between moves (never mid-move).
    func cancelReorganize() async {
        guard !previewMode, step == .reorganizing, !reorgCancelRequested else { return }
        reorgCancelRequested = true
        reorgMessage = "Stopping after the current folder…"
        do {
            let _: CancelResponse = try await bridge.send(method: "cancel_reorganize")
        } catch {
            // Best effort
        }
    }

    /// App quit while a render / reorganize runs: ask the bridge to stop
    /// (fire-and-forget; the quit can't wait for an answer).
    func requestStopForQuit() {
        guard !previewMode else { return }
        switch step {
        case .rendering: bridge.sendWithoutReply(method: "cancel")
        case .reorganizing: bridge.sendWithoutReply(method: "cancel_reorganize")
        default: break
        }
    }

    // MARK: - Reorganize Actions

    func detectReorgLog() async {
        await detectReorgLog(generation: nil)
    }

    /// `generation`: drop the answer if a newer scan started meanwhile.
    private func detectReorgLog(generation: Int?) async {
        guard !previewMode, let folder = selectedFolder else { return }
        let found: ReorgLogInfo?
        do {
            let result: ReorgLogInfo = try await bridge.send(
                method: "detect_reorg_log",
                params: ["path": folder.path]
            )
            found = result.found ? result : nil
        } catch {
            found = nil
        }
        if let generation, generation != scanGeneration { return }
        detectedReorgLog = found
    }

    func detectJobName() async {
        guard !previewMode, let folder = selectedFolder else { return }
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

    /// Open the Organize sheet: detect the job name and build the plan.
    func openReorganize() async {
        guard !previewMode, step == .ready else { return }
        reorgPlan = nil
        reorgPlanGeneration += 1     // drop any plan still in flight
        reorgNeedsReplan = false     // a fresh preview supersedes the notice
        isBuildingReorgPlan = true
        showReorganize = true
        defer { isBuildingReorgPlan = reorgPlanBuildsInFlight > 0 }
        await detectJobName()
        await buildReorgPlan()
    }

    /// Build (or rebuild) the Organize preview. Each call takes a new
    /// generation; only the newest response is applied, and only while the
    /// sheet is still open. isBuildingReorgPlan stays set until every request
    /// has returned, which keeps Organize disabled while a plan the user
    /// hasn't seen yet is on its way.
    func buildReorgPlan(jobName: String? = nil) async {
        guard !previewMode, let folder = selectedFolder else { return }
        errorMessage = nil
        reorgPlanGeneration += 1
        let generation = reorgPlanGeneration
        reorgPlanBuildsInFlight += 1
        isBuildingReorgPlan = true
        defer {
            reorgPlanBuildsInFlight = max(0, reorgPlanBuildsInFlight - 1)
            isBuildingReorgPlan = reorgPlanBuildsInFlight > 0
        }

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
            guard generation == reorgPlanGeneration, showReorganize else { return }
            reorgPlan = plan
            reorgJobName = plan.jobName
        } catch {
            guard generation == reorgPlanGeneration, showReorganize else { return }
            showReorganize = false
            errorBanner = "Couldn't plan the reorganization: \(error.localizedDescription)"
        }
    }

    /// Set when execute returns `replan_required` — the workflow re-presents the
    /// rebuilt plan for review instead of treating the response as success.
    var reorgNeedsReplan: Bool = false

    func executeReorganize() async {
        guard !previewMode, step == .ready, canExecuteReorganize else { return }
        step = .reorganizing
        isUndoingReorg = false
        reorgCancelRequested = false
        reorgProgress = 0
        reorgMessage = "Starting reorganization…"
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
                guard let self else { return }
                self.reorgProgress = update.pct
                if !self.reorgCancelRequested { self.reorgMessage = update.message }
            }

            // The job name changed and the rebuilt plan still has unresolved
            // items — re-present it for review rather than reporting success.
            if result.replanRequired == true, let plan = result.plan {
                reorgPlanGeneration += 1
                reorgPlan = plan
                reorgJobName = plan.jobName
                reorgNeedsReplan = true
                reorgProgress = 0
                reorgMessage = ""
                step = .ready
                showReorganize = true
                return
            }

            reorgResult = result
            reorgProgress = 100
            reorgMessage = reorgCancelRequested ? "Reorganization stopped" : "Reorganization complete"
            reorgNeedsReplan = false
            step = .reorganizeComplete
        } catch {
            errorMessage = error.localizedDescription
            step = .error
        }
    }

    func undoReorganize(logPath: String? = nil) async {
        guard !previewMode,
              let path = logPath ?? reorgResult?.logPath ?? detectedReorgLog?.logPath else { return }
        guard step == .ready || step == .reorganizeComplete else { return }
        showReorganize = false
        step = .reorganizing
        isUndoingReorg = true
        reorgCancelRequested = false
        reorgProgress = 0
        reorgMessage = "Undoing reorganization…"
        reorgResult = nil
        errorMessage = nil

        do {
            let result: ReorgExecuteResult = try await bridge.sendStreaming(
                method: "reorganize_undo",
                params: ["log_path": path]
            ) { [weak self] update in
                guard let self else { return }
                self.reorgProgress = update.pct
                if !self.reorgCancelRequested { self.reorgMessage = update.message }
            }

            let stopped = result.cancelled == true || reorgCancelRequested
            if result.success && !stopped {
                // Folders are back where they were: rescan the original folder.
                reorgResult = nil
                detectedReorgLog = nil
                if let folder = selectedFolder, FileManager.default.fileExists(atPath: folder.path) {
                    step = .idle
                    await scan(folder: folder)
                } else {
                    reset()
                }
            } else {
                reorgResult = result
                reorgProgress = 100
                reorgMessage = stopped ? "Undo stopped before every folder moved back"
                                       : "Undo completed with errors"
                step = .reorganizeComplete
            }
        } catch {
            errorMessage = error.localizedDescription
            step = .error
        }
    }

    /// Re-scan the organized root after a reorganize so the user lands on the
    /// moved cards, ready to transcode.
    func continueAfterReorganize() async {
        let root = reorgPlan?.rootPath ?? selectedFolder?.path
        guard let root else { return }
        let url = URL(fileURLWithPath: root)
        // Old assignments are keyed by pre-move paths; start the new job clean.
        step = .idle
        await scan(folder: url)
    }

    // MARK: - Output Profiles

    var canChangeEmotionStudiosMode: Bool {
        (step == .idle || step == .ready) && !showProfilesEditor && !showReorganize
            && !isCheckingProfile && !isRefreshingPreflight
    }

    func setEmotionStudiosMode(_ enabled: Bool) async {
        guard enabled != emotionStudiosMode, canChangeEmotionStudiosMode else { return }
        emotionStudiosMode = enabled
        guard !previewMode else { return }
        UserDefaults.standard.set(enabled, forKey: Self.emotionStudiosModeKey)
        if step == .ready {
            preflightRefreshTask?.cancel()
            await refreshPreflightForDestination()
        }
    }

    private func addProfileParam(to params: inout [String: Any]) {
        if emotionStudiosMode {
            params["output_profile"] = OutputProfile.emotionStudiosID
        } else if let profile = selectedProfile {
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
        guard !previewMode else { return }
        do {
            let response: OutputProfilesResponse = try await bridge.send(method: "output_profiles")
            apply(response)
        } catch {
            profileLoadWarnings = ["Couldn't load output profiles: \(error.localizedDescription)"]
        }
    }

    /// Choose the profile renders use. Saved right away; with a folder
    /// loaded the codec, size estimate and disk-space check refresh in place.
    func selectProfile(_ id: String) async {
        guard !emotionStudiosMode, id != OutputProfile.emotionStudiosID, id != selectedProfileID,
              outputProfiles.contains(where: { $0.id == id }) else { return }
        selectedProfileID = id
        guard !previewMode else { return }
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
        guard !previewMode else { return }
        let response: OutputProfilesResponse = try await bridge.send(
            method: "save_output_profiles",
            params: ["profiles": profiles.map { $0.bridgeObject() }, "selected_id": selecting]
        )
        apply(response)
        await refreshProfileCheck()
    }

    /// Resolve just connected: fetch its formats/codecs in the background so
    /// the profile editor opens with them already loaded.
    private func prefetchRenderOptionsIfNeeded() {
        guard !previewMode, step == .idle || step == .ready,
              renderOptions == nil, !isLoadingRenderOptions else { return }
        Task { [weak self] in await self?.loadRenderOptions() }
    }

    /// Ask Resolve which formats and codecs it can render (profile editor).
    func loadRenderOptions() async {
        guard !previewMode, !isLoadingRenderOptions else { return }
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
        guard !previewMode, step == .ready else { return }
        // Nothing checked yet for this folder: the full refresh covers it.
        guard preflightResult != nil else {
            await refreshPreflightForDestination()
            return
        }
        let generation = scanGeneration
        isCheckingProfile = true
        defer { isCheckingProfile = false }
        var params: [String: Any] = [:]
        addProfileParam(to: &params)
        do {
            let response: ProfileCheckResponse = try await bridge.send(
                method: "check_output_profile", params: params
            )
            guard generation == scanGeneration else { return }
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
            guard generation == scanGeneration else { return }
            preflightResult?.profileCheck = ProfileCheck(
                status: "error",
                message: "Couldn't check the output profile: \(error.localizedDescription)",
                profileId: activeProfileID, profileName: selectedProfile?.name,
                formatLabel: nil, codecLabel: nil, fileExtension: nil, summary: nil
            )
        }
    }

    // MARK: - Output Validation

    func chooseCustomOutputFolder() {
        let panel = NSOpenPanel()
        panel.title = "Choose Proxy Destination"
        panel.canChooseFiles = false
        panel.canChooseDirectories = true
        panel.canCreateDirectories = true
        panel.allowsMultipleSelection = false
        panel.prompt = "Use Folder"
        let defaults = UserDefaults.standard
        if let current = customOutputPath {
            panel.directoryURL = URL(fileURLWithPath: current)
        } else if !previewMode, let last = defaults.string(forKey: Self.lastCustomOutputDirKey),
                  FileManager.default.fileExists(atPath: last) {
            panel.directoryURL = URL(fileURLWithPath: last)
        }
        if panel.runModal() == .OK, let url = panel.url {
            customOutputPath = url.path
            if !previewMode { defaults.set(url.path, forKey: Self.lastCustomOutputDirKey) }
        }
    }

    /// Check the custom destination (exists, writable, enough free space for
    /// the estimate) off the main thread on a dedicated serial queue (single-
    /// flight, so a stalled mount can never starve Swift's cooperative pool).
    /// A newer call supersedes an older one still running; Start waits for
    /// the check (isValidatingCustomOutput).
    func validateCustomOutput() {
        customOutputValidationGeneration += 1
        guard outputMode == "custom_root", let path = customOutputPath else {
            customOutputError = nil
            customOutputValidationDirty = false
            finishCustomOutputValidation()
            return
        }
        guard !previewMode else { return }

        isValidatingCustomOutput = true
        if customOutputValidationInFlight {
            customOutputValidationDirty = true
            return
        }
        customOutputValidationInFlight = true
        customOutputValidationDirty = false

        let generation = customOutputValidationGeneration
        let estimateGb = preflightResult?.estimatedSizeGb
        let recentlyWritable = customOutputWritableAt[path].map {
            Date().timeIntervalSince($0) < Self.writableCacheSeconds
        } ?? false

        customOutputValidationQueue.async { [weak self] in
            let outcome = Self.checkCustomOutput(
                path: path, estimateGb: estimateGb, skipWriteTest: recentlyWritable
            )
            Task { @MainActor [weak self] in
                guard let self else { return }
                self.customOutputValidationInFlight = false
                if self.customOutputValidationDirty {
                    self.customOutputValidationDirty = false
                    self.validateCustomOutput()
                    return
                }
                guard generation == self.customOutputValidationGeneration else { return }
                if outcome.writable {
                    if !recentlyWritable { self.customOutputWritableAt[path] = Date() }
                } else {
                    self.customOutputWritableAt[path] = nil
                }
                self.customOutputError = outcome.error
                self.finishCustomOutputValidation()
            }
        }
    }

    private func finishCustomOutputValidation() {
        isValidatingCustomOutput = false
        let waiters = customOutputValidationWaiters
        customOutputValidationWaiters.removeAll()
        for waiter in waiters { waiter.resume() }
    }

    private struct CustomOutputCheck: Sendable {
        var error: String?
        var writable: Bool
    }

    /// The destination checks themselves (runs on a background thread).
    private nonisolated static func checkCustomOutput(
        path: String, estimateGb: Double?, skipWriteTest: Bool
    ) -> CustomOutputCheck {
        let url = URL(fileURLWithPath: path)
        let fm = FileManager()

        // Check directory exists and is writable (isWritableFile is unreliable on dirs)
        var isDir: ObjCBool = false
        guard fm.fileExists(atPath: path, isDirectory: &isDir), isDir.boolValue else {
            return CustomOutputCheck(error: "Folder does not exist", writable: false)
        }
        if !skipWriteTest {
            let testFile = url.appendingPathComponent(".proxy_write_test")
            if !fm.createFile(atPath: testFile.path, contents: nil) {
                return CustomOutputCheck(error: "Folder is not writable", writable: false)
            }
            try? fm.removeItem(at: testFile)
        }

        // Check disk space against preflight estimate
        if let estimateGb,
           let values = try? url.resourceValues(forKeys: [.volumeAvailableCapacityForImportantUsageKey]),
           let available = values.volumeAvailableCapacityForImportantUsage {
            let availableGb = Double(available) / 1_073_741_824
            if availableGb < estimateGb {
                return CustomOutputCheck(
                    error: String(format: "Only %.1f GB available, need ~%.1f GB", availableGb, estimateGb),
                    writable: true)
            }
        }
        return CustomOutputCheck(error: nil, writable: true)
    }

    /// Clips Start will render (nil until the first destination check).
    var clipsToRender: Int? { preflightResult?.clipsToRender }

    /// Whether the Start button is enabled.
    var canStartRender: Bool {
        guard step == .ready, resolveConnected else { return false }
        guard preflightResult?.isReady == true, !isCheckingProfile else { return false }
        if selectedCardSources.isEmpty { return false }
        // Nothing left to render (with force_rerender on, refresh_destination
        // reports every selected clip here, so this opens up again).
        if preflightResult?.clipsToRender == 0 { return false }
        if isRefreshingPreflight || refreshError != nil { return false }
        if outputMode == "custom_root" {
            return customOutputPath != nil && customOutputError == nil && !isValidatingCustomOutput
        }
        return true
    }

    /// Why Start is disabled, in a few words (nil when it's enabled).
    var startBlockedReason: String? {
        if canStartRender { return nil }
        if selectedCardSources.isEmpty { return "Select at least one card" }
        if outputMode == "custom_root" && customOutputPath == nil { return "Choose a destination folder" }
        if let error = customOutputError, outputMode == "custom_root" { return error }
        if let pf = preflightResult, !pf.blockingErrors.isEmpty { return pf.blockingErrors[0] }
        if let error = refreshError, !isRefreshingPreflight { return error }
        if preflightResult?.clipsToRender == 0 {
            if selectedCards.contains(where: { ($0.proxyConflictCount ?? 0) > 0 }) {
                return "Conflicting proxies in destination — enable Re-render or pick a new folder"
            }
            return "Every selected clip already has a proxy"
        }
        if !resolveConnected { return "Open DaVinci Resolve to render" }
        if isSyncingResolve && isRefreshingPreflight { return "Reading clips in Resolve…" }
        if preflightResult == nil || isRefreshingPreflight || isCheckingProfile
            || (outputMode == "custom_root" && isValidatingCustomOutput) { return "Checking destination…" }
        return nil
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

    /// Why the typed job name can't be used (one folder name only).
    var reorgJobNameProblem: String? {
        let name = reorgJobName.trimmingCharacters(in: .whitespaces)
        if name.contains("/") || name.contains(":") || name.contains("\\") {
            return "A job name is one folder name: no “/”, “\\” or “:”."
        }
        if name.contains("..") { return "A job name can't contain “..”." }
        // "." or ". " would vanish (or name the parent) as a folder name.
        if !name.isEmpty && name.trimmingCharacters(in: CharacterSet(charactersIn: ". ")).isEmpty {
            return "A job name needs at least one letter or number."
        }
        return nil
    }

    /// The job name was edited after the preview was built (and the layout
    /// uses one): Organize waits for an updated preview.
    var reorgJobNameIsStale: Bool {
        guard let plan = reorgPlan,
              ReorgFolderTemplate(rawValue: reorgFolderTemplate)?.usesJobName ?? true else { return false }
        return reorgJobName != plan.jobName
    }

    /// True when every needs_review card in the plan has an assignment. Blocked
    /// (collision) items do NOT block execution — the engine leaves them out of
    /// the executable moves (they stay where they are) until resolved.
    var canExecuteReorganize: Bool {
        // Never while a rebuilt plan is on its way: Return right after
        // "Fix All" must not execute a plan the user hasn't seen.
        guard reorgPlan != nil, !isBuildingReorgPlan else { return false }
        // Never execute a root the user hasn't previewed.
        guard !reorgJobNameIsStale, reorgJobNameProblem == nil else { return false }
        return pendingReviewCount == 0
    }

    /// Cards flagged needs_review that the user hasn't labeled yet.
    var needsReviewCardCount: Int {
        cards.filter { $0.needsReviewFlag && !hasLabel(source: $0.assignmentKey) }.count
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

    /// Apply several shoot-date overrides at once (e.g. "Fix All" on the
    /// clock-reset banner) and rebuild the reorganize preview ONCE, instead
    /// of one overlapping plan request per card.
    func applyDateOverrides(_ overrides: [String: String]) async {
        guard !overrides.isEmpty else { return }
        for (source, date) in overrides {
            setDateOverride(source: source, date: date)
        }
        guard !previewMode else { return }
        await buildReorgPlan(jobName: reorgJobName)
    }

    /// True when the user labeled this source's camera.
    func hasLabel(source: String) -> Bool {
        !(cameraAssignments[source]?.isEmpty ?? true)
    }

    /// True when the user labeled or dated this source.
    func hasOverride(source: String) -> Bool {
        hasLabel(source: source) || !(reorgDateOverrides[source]?.isEmpty ?? true)
    }

    /// Record a camera assignment for a card source (render routing and the
    /// reorganize plan both use it).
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

    // MARK: - Reset

    /// Per-job state a new scan or a reset clears (the profile, project mode
    /// and recent folders are app-wide and survive).
    private func resetJobState() {
        scanGeneration += 1
        preflightRefreshTask?.cancel()
        preflightResult = nil
        isSyncingResolve = false
        resolveSynced = false
        resolveSyncError = nil
        refreshError = nil
        isRefreshingPreflight = false
        reorgPlan = nil
        reorgPlanGeneration += 1
        reorgJobName = ""
        reorgProgress = 0
        reorgMessage = ""
        reorgResult = nil
        reorgNeedsReplan = false
        showReorganize = false
        detectedReorgLog = nil
        cameraAssignments = [:]
        confirmedSources = []
        reorgDateOverrides = [:]
        reorgFolderTemplate = ReorgFolderTemplate.standard.rawValue
        forceRerender = false
        renderProgress = 0
        renderMessage = ""
        renderTimelines = []
        renderJobs = []
        renderEtaSeconds = nil
        renderResult = nil
        userRequestedCancel = false
        isUndoingReorg = false
        reorgCancelRequested = false
    }

    func reset() {
        step = .idle
        resetJobState()
        outputMode = "sibling"
        customOutputPath = nil
        selectedFolder = nil
        cards = []
        skippedInCameraProxies = []
        selectedCardSources = []
        errorMessage = nil
        errorIsEmptyFolder = false
    }

    /// The profile editor can open: profiles are loaded (an empty list would
    /// save over the user's file), no render, no Organize sheet on top.
    var canOpenProfilesEditor: Bool {
        !emotionStudiosMode && !outputProfiles.isEmpty
            && step != .rendering && step != .reorganizing && !showReorganize
    }

}
