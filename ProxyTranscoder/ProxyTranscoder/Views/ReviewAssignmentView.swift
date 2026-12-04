import SwiftUI

// MARK: - Needs-Review Card (Phase 5)

/// Surfaces every needs_review card the engine refused to auto-route, plus
/// blocked collision items. The user assigns a camera (tap a candidate chip OR
/// type a custom model) per card; blocked items get a confirm/keep-separate
/// affordance. Reorg execution is gated until every needs_review card is
/// assigned. Rebuilds the plan when an assignment is committed.
struct ReviewAssignmentCard: View {
    @Environment(AppState.self) private var appState
    let plan: ReorgPlanResult

    private var needsReview: [ReorgNeedsReviewInfo] { plan.needsReview ?? [] }
    private var blocked: [ReorgBlockedInfo] { plan.blocked ?? [] }

    var body: some View {
        SectionCard(
            title: "Needs Review",
            symbol: "person.crop.circle.badge.questionmark",
            tone: allResolved ? .green : .orange,
            trailing: gateSummary
        ) {
            VStack(alignment: .leading, spacing: Spacing.md) {
                Text("These cards couldn't be identified with confidence, or their destination collides with another card. Resolve each one before reorganizing — moving original media is hard to undo by hand.")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)

                ForEach(needsReview) { item in
                    NeedsReviewRow(item: item)
                    if item.id != needsReview.last?.id || !blocked.isEmpty {
                        Divider()
                    }
                }

                ForEach(blocked) { item in
                    BlockedRow(item: item)
                    if item.id != blocked.last?.id {
                        Divider()
                    }
                }
            }
        }
    }

    /// Blocked items the user hasn't (or can't) resolve here; they stay in
    /// place when organizing.
    private var unresolvedBlocked: Int {
        blocked.filter { !($0.isConfirmable && appState.confirmedSources.contains($0.source)) }.count
    }

    private var allResolved: Bool { appState.pendingReviewCount == 0 && unresolvedBlocked == 0 }

    private var gateSummary: String {
        let pending = appState.pendingReviewCount
        if allResolved { return needsReview.isEmpty ? "All resolved" : "All assigned" }
        var parts: [String] = []
        if pending > 0 { parts.append("\(pending) of \(needsReview.count) to label") }
        if unresolvedBlocked > 0 { parts.append("\(unresolvedBlocked) blocked") }
        return parts.joined(separator: " · ")
    }
}

// MARK: - Needs-Review Row

private struct NeedsReviewRow: View {
    @Environment(AppState.self) private var appState
    let item: ReorgNeedsReviewInfo

    @State private var customLabel: String = ""

    private var currentAssignment: String? {
        appState.cameraAssignments[item.source]
    }

    private var isAssigned: Bool {
        !(currentAssignment?.trimmingCharacters(in: .whitespaces).isEmpty ?? true)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: Spacing.sm) {
            HStack(spacing: Spacing.xs) {
                Image(systemName: isAssigned ? "checkmark.circle.fill" : "questionmark.circle.fill")
                    .foregroundStyle(isAssigned ? .green : .orange)
                VStack(alignment: .leading, spacing: 2) {
                    Text(item.cardId)
                        .font(.body)
                        .fontWeight(.medium)
                    Text(relativePath(item.source))
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                        .truncationMode(.head)
                        .help(item.source)
                }
                Spacer()
                Chip(text: Format.plural(item.clipCount, "clip"), tone: .neutral, monospacedDigits: true)
            }

            HStack(spacing: Spacing.xs) {
                Image(systemName: "exclamationmark.triangle")
                    .font(.caption)
                    .foregroundStyle(.orange)
                Text(humanReason(item.reviewReason))
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }

            // Candidate chips — tap to assign.
            if !item.candidates.isEmpty {
                FlowChips(
                    candidates: item.candidates,
                    suggested: item.suggestedLabel,
                    selected: currentAssignment,
                    onSelect: { label in
                        appState.assignCamera(source: item.source, label: label)
                        customLabel = ""
                        rebuild()
                    }
                )
            }

            // Custom model entry.
            HStack(spacing: Spacing.sm) {
                TextField("Custom model…", text: $customLabel)
                    .textFieldStyle(.roundedBorder)
                    .onSubmit { commitCustom() }
                Button("Assign") { commitCustom() }
                    .buttonStyle(.bordered)
                    .disabled(customLabel.trimmingCharacters(in: .whitespaces).isEmpty)
                if isAssigned {
                    Button {
                        appState.assignCamera(source: item.source, label: "")
                        rebuild()
                    } label: {
                        Image(systemName: "xmark.circle")
                    }
                    .buttonStyle(.borderless)
                    .help("Clear assignment")
                }
            }
        }
        .padding(.vertical, Spacing.xs)
    }

    private func commitCustom() {
        let trimmed = customLabel.trimmingCharacters(in: .whitespaces)
        guard !trimmed.isEmpty else { return }
        appState.assignCamera(source: item.source, label: trimmed)
        rebuild()
    }

    /// Rebuild the plan so the move tree + remaining needs_review reflect the
    /// assignment. Re-uses the current job name.
    private func rebuild() {
        Task { await appState.buildReorgPlan(jobName: appState.reorgJobName) }
    }
}

// MARK: - Blocked Collision Row

private struct BlockedRow: View {
    @Environment(AppState.self) private var appState
    let item: ReorgBlockedInfo

    /// Only a confirmable block (two offloads of one card) is resolved by
    /// the checkbox; everything else needs the folders moved / relabeled.
    private var isConfirmed: Bool {
        item.isConfirmable && appState.confirmedSources.contains(item.source)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: Spacing.sm) {
            HStack(spacing: Spacing.xs) {
                Image(systemName: isConfirmed ? "checkmark.shield.fill" : "exclamationmark.octagon.fill")
                    .foregroundStyle(isConfirmed ? .green : .red)
                VStack(alignment: .leading, spacing: 2) {
                    Text(item.reel.isEmpty ? item.cameraModel : item.reel)
                        .font(.body)
                        .fontWeight(.medium)
                    Text(relativePath(item.source))
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                        .truncationMode(.head)
                        .help(item.source)
                }
                Spacer()
                if isConfirmed {
                    Chip(text: "Kept separate", symbol: "checkmark", tone: .success)
                } else {
                    Chip(text: "Stays in place", symbol: "hand.raised", tone: .danger)
                        .help("Blocked folders are left where they are when you organize.")
                }
            }

            HStack(alignment: .top) {
                Text(humanBlockedReason(item.reason))
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
                Spacer()
                if appState.hasOverride(source: item.source) {
                    Button("Reset Override") {
                        appState.assignCamera(source: item.source, label: "")
                        appState.setDateOverride(source: item.source, date: "")
                        Task { await appState.buildReorgPlan(jobName: appState.reorgJobName) }
                    }
                    .controlSize(.small)
                    .help("Clear the label/date you set for this folder")
                }
            }

            if item.isConfirmable {
                Toggle(isOn: Binding(
                    get: { isConfirmed },
                    set: { _ in
                        appState.toggleConfirm(source: item.source)
                        Task { await appState.buildReorgPlan(jobName: appState.reorgJobName) }
                    }
                )) {
                    Text("Keep separate (route both offloads)")
                        .font(.caption)
                }
                .toggleStyle(.checkbox)
                .help("These are different offloads of the same card: organize both, each into its own folder.")
            }
        }
        .padding(.vertical, Spacing.xs)
    }
}

// MARK: - Candidate Chips (wrapping)

private struct FlowChips: View {
    let candidates: [CameraCandidate]
    let suggested: String
    let selected: String?
    let onSelect: (String) -> Void

    var body: some View {
        // Deduplicate by label and include the suggested label as a chip too.
        let labels = orderedLabels()
        ViewThatFits(in: .horizontal) {
            HStack(spacing: Spacing.xs) { chips(labels) }
            // Wrap when there are too many to fit on one line.
            VStack(alignment: .leading, spacing: Spacing.xs) {
                ForEach(rows(labels), id: \.self) { row in
                    HStack(spacing: Spacing.xs) { chips(row) }
                }
            }
        }
    }

    @ViewBuilder
    private func chips(_ labels: [String]) -> some View {
        ForEach(labels, id: \.self) { label in
            CandidateChip(
                label: label,
                isSuggested: label == suggested,
                isSelected: label == selected,
                onTap: { onSelect(label) }
            )
        }
    }

    private func orderedLabels() -> [String] {
        var seen = Set<String>()
        var result: [String] = []
        let suggestedTrim = suggested.trimmingCharacters(in: .whitespaces)
        if !suggestedTrim.isEmpty, seen.insert(suggestedTrim).inserted {
            result.append(suggestedTrim)
        }
        for c in candidates {
            let label = c.cameraLabel.trimmingCharacters(in: .whitespaces)
            if !label.isEmpty, seen.insert(label).inserted {
                result.append(label)
            }
        }
        return result
    }

    /// Naive chunk into rows of 3 for the wrapped fallback.
    private func rows(_ labels: [String]) -> [[String]] {
        stride(from: 0, to: labels.count, by: 3).map {
            Array(labels[$0..<min($0 + 3, labels.count)])
        }
    }
}

private struct CandidateChip: View {
    let label: String
    let isSuggested: Bool
    let isSelected: Bool
    let onTap: () -> Void

    var body: some View {
        Button(action: onTap) {
            HStack(spacing: 4) {
                if isSelected {
                    Image(systemName: "checkmark")
                }
                Text(label)
                if isSuggested && !isSelected {
                    Text("suggested")
                        .font(.caption2)
                        .foregroundStyle(Color.accentColor.opacity(0.75))
                }
            }
            .font(.caption)
            .foregroundStyle(isSelected ? Color.white : .accentColor)
            .padding(.horizontal, Spacing.sm)
            .padding(.vertical, 4)
            .background(
                isSelected ? AnyShapeStyle(Color.accentColor)
                           : AnyShapeStyle(Color.accentColor.opacity(0.15)),
                in: Capsule()
            )
        }
        .buttonStyle(.plain)
    }
}

// MARK: - Helpers

extension ReorgBlockedInfo {
    /// `confirm: true` resolves this block: two offloads of the same card
    /// identity. (A true duplicate destination, a self-nested move, a folder
    /// holding another card, unidentified video or a bad date can't be
    /// confirmed away; the engine would still block them.)
    var isConfirmable: Bool {
        let code = reason.lowercased()
        return code.hasPrefix("offload-collision") || code.hasPrefix("collision")
    }
}

/// Readable text for a blocked item's engine reason code (never a raw code).
func humanBlockedReason(_ reason: String) -> String {
    let lower = reason.lowercased()
    let detail = reason.split(separator: ":", maxSplits: 1).dropFirst().first
        .map { $0.trimmingCharacters(in: .whitespaces) } ?? ""
    /// The first 'quoted' name in the engine's detail text, if any.
    func quoted() -> String? {
        guard let start = reason.firstIndex(of: "'") else { return nil }
        let rest = reason[reason.index(after: start)...]
        guard let end = rest.firstIndex(of: "'") else { return nil }
        let name = String(rest[..<end])
        return name.isEmpty ? nil : name
    }
    if lower.hasPrefix("invalid-date-override") {
        return "The shoot date you entered isn't valid\(detail.isEmpty ? "" : " (\(detail))"). Reset or fix the override."
    }
    if lower.hasPrefix("offload-collision") || lower.hasPrefix("collision") {
        return "Another folder holds an offload of the same card (same reel name). Neither moves until you confirm they're separate offloads."
    }
    if lower.hasPrefix("duplicate-destination") {
        return "Another card would land in the same destination folder. Give one of them a different camera label or shoot date to organize both."
    }
    if lower.hasPrefix("destination-occupied") {
        let name = quoted().map { " (\($0))" } ?? ""
        return "An already-organized folder\(name) sits at this destination. Rename or move one of them first."
    }
    if lower.hasPrefix("self-nested") {
        return "Its destination is inside this folder itself, so it can't be moved there. Move it out of the way first."
    }
    if lower.hasPrefix("contains-other-card") {
        let name = quoted().map { " (\($0))" } ?? ""
        return "This folder also holds another camera card\(name). Moving it would carry that card along, so move them apart first."
    }
    if lower.hasPrefix("unidentified-video") {
        return "Unidentified clips share this folder with other camera cards. Move them apart first."
    }
    if lower.hasPrefix("unclassified-media") {
        if lower.contains("dng") {
            return "Holds a DNG sequence that isn't on a recognized camera card, so it's left where it is."
        }
        return "Holds media that isn't recognized as camera, audio or photo files, so it's left where it is."
    }
    if lower.contains("audio folder contains video") {
        return "This sound folder also contains video, so it isn't filed under Audio. Separate the video first."
    }
    if lower.contains("photo folder contains video") {
        return "This photo folder also contains video, so it isn't filed under Photos. Separate the video first."
    }
    // Unknown code: drop a "code:" prefix's dashes rather than show it raw.
    let parts = reason.split(separator: ":", maxSplits: 1).map(String.init)
    guard let head = parts.first, !head.isEmpty else { return "Held back for review." }
    let readable = head.replacingOccurrences(of: "-", with: " ")
    let sentence = readable.prefix(1).uppercased() + readable.dropFirst()
    return parts.count > 1 ? "\(sentence): \(parts[1].trimmingCharacters(in: .whitespaces))" : sentence
}

/// Show a readable, shortened relative path (last 3 components).
func relativePath(_ path: String) -> String {
    let comps = path.split(separator: "/").map(String.init)
    guard comps.count > 3 else { return path }
    return ".../" + comps.suffix(3).joined(separator: "/")
}

/// Turn an engine review_reason code into a human-friendly explanation.
func humanReason(_ reason: String) -> String {
    let parts = reason.split(separator: ":", maxSplits: 1).map(String.init)
    let code = parts.first ?? reason
    let detail = parts.count > 1 ? parts[1] : ""
    switch code {
    case "generic":
        return "Only the camera brand (\(detail)) was detected — pick the specific model."
    case "conflicting":
        return "Conflicting detection: \(detail). Choose which camera is correct."
    case "mixed-model":
        return "Clips on this card resolved to different models (\(detail)). Confirm the model."
    case "invalid-label":
        return "The detected label (\(detail)) isn't a valid camera model."
    case "low-confidence":
        return "Low-confidence detection (\(detail)). Confirm the camera before moving."
    case "unidentified-camera":
        return "No camera claimed these clips. Name the camera to reorganize them (they still transcode either way)."
    default:
        return reason.isEmpty ? "Needs camera assignment." : reason.replacingOccurrences(of: ":", with: ": ")
    }
}
