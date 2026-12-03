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
            tone: appState.pendingReviewCount > 0 ? .orange : .green,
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

    private var gateSummary: String {
        let pending = appState.pendingReviewCount
        if pending == 0 { return "All assigned" }
        return "\(pending) of \(needsReview.count) pending"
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
                Chip(text: "\(item.clipCount) clips", tone: .neutral, monospacedDigits: true)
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

    private var isConfirmed: Bool { appState.confirmedSources.contains(item.source) }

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
                Chip(text: "Blocked", symbol: "hand.raised", tone: .danger)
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

/// Readable text for a blocked item's engine reason code.
func humanBlockedReason(_ reason: String) -> String {
    if reason.hasPrefix("invalid-date-override") {
        let detail = reason.split(separator: ":", maxSplits: 1).dropFirst().first.map(String.init) ?? ""
        return "The shoot date you entered isn't valid\(detail.isEmpty ? "" : " (\(detail.trimmingCharacters(in: .whitespaces)))"). Reset or fix the override."
    }
    return reason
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
