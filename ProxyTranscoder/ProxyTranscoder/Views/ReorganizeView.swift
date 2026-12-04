import SwiftUI
import AppKit

struct ReorganizeView: View {
    @Environment(AppState.self) private var appState
    @Environment(\.dismiss) private var dismiss
    @State private var expandedIds: Set<String> = []
    @State private var treeInitialized = false

    var body: some View {
        VStack(spacing: 0) {
            header

            Divider()

            if let plan = appState.reorgPlan {
                ScrollView {
                    VStack(alignment: .leading, spacing: Spacing.md) {
                        if appState.reorgNeedsReplan {
                            ReplanBanner { appState.reorgNeedsReplan = false }
                        }

                        JobNameCard(rootPath: plan.rootPath)

                        // Needs-review / blocked cards must be resolved before
                        // reorganizing (Phase 5). Surfaced above the preview.
                        if hasReviewItems(plan) {
                            ReviewAssignmentCard(plan: plan)
                        }

                        if let conflicts = plan.conflicts, !conflicts.isEmpty {
                            ConflictsCard(conflicts: conflicts)
                        }

                        let clockResets = clockResetWarnings(plan)
                        let otherWarnings = warningsExcludingReviewLines(
                            plan, lines: warningsExcludingClockResets(plan, shown: clockResets))
                        if !otherWarnings.isEmpty {
                            IssuesListCard(
                                title: "Warnings",
                                symbol: "exclamationmark.triangle",
                                tone: .orange,
                                items: otherWarnings
                            )
                        }

                        if !clockResets.isEmpty {
                            ClockResetCard(warnings: clockResets)
                        }

                        PreviewCard(
                            plan: plan,
                            expandedIds: $expandedIds
                        )
                    }
                    .padding(Spacing.lg)
                }

                footer(plan: plan)
            } else {
                VStack(spacing: Spacing.md) {
                    ProgressView()
                    Text("Building reorganization plan…")
                        .font(.subheadline)
                        .foregroundStyle(.secondary)
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity)
            }
        }
        .frame(minWidth: 620, idealWidth: 640, minHeight: 520, idealHeight: 560)
        .onAppear {
            if !treeInitialized, let plan = appState.reorgPlan {
                expandedIds = defaultExpansion(plan: plan)
                treeInitialized = true
            }
        }
        // Keyed on the plan's date / media groups (not just the move count),
        // so "Fix All" / "Use date" moving cards into a new date group opens it.
        .onChange(of: groupKey(appState.reorgPlan)) { _, _ in
            if let plan = appState.reorgPlan {
                expandedIds = defaultExpansion(plan: plan)
            }
        }
    }

    private var header: some View {
        HStack {
            Text("Reorganize Footage")
                .font(.headline)

            Spacer()

            Button {
                dismiss()
            } label: {
                Image(systemName: "xmark")
                    .foregroundStyle(.secondary)
            }
            .buttonStyle(.borderless)
            .help("Close without reorganizing")
            // While the plan is still building there's no footer: Escape
            // closes from here.
            .keyboardShortcut(appState.reorgPlan == nil ? .cancelAction : nil)
        }
        .padding(Spacing.md)
    }

    private func footer(plan: ReorgPlanResult) -> some View {
        let pending = appState.pendingReviewCount
        let moveCount = plan.moves.count
        let nothingToMove = moveCount == 0 && pending == 0
        // "Already organized" only when nothing is held back for review.
        let cleanInPlace = nothingToMove && !hasReviewItems(plan) && plan.alreadyOrganizedCount > 0
        return HStack(spacing: Spacing.sm) {
            if pending > 0 {
                Label(
                    "\(Format.plural(pending, "card")) need\(pending == 1 ? "s" : "") review before reorganizing",
                    systemImage: "exclamationmark.triangle.fill"
                )
                .font(.subheadline)
                .foregroundStyle(.orange)
            } else if appState.reorgJobNameIsStale && !nothingToMove {
                Label("Job name changed: update the preview first", systemImage: "arrow.clockwise.circle")
                    .font(.subheadline)
                    .foregroundStyle(.orange)
            } else if nothingToMove {
                Label(cleanInPlace
                      ? "Already organized — nothing to move"
                      : "Nothing to move",
                      systemImage: "checkmark.circle")
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
            } else {
                Text("\(Format.plural(moveCount, "folder")) to move"
                     + (plan.alreadyOrganizedCount > 0 ? " · \(plan.alreadyOrganizedCount) in place" : ""))
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
                    .monospacedDigit()
            }

            Spacer()

            Button(nothingToMove ? "Close" : "Cancel") {
                dismiss()
            }
            .buttonStyle(.bordered)
            .controlSize(.large)
            .keyboardShortcut(.cancelAction)

            if !nothingToMove {
                Button {
                    dismiss()
                    Task { await appState.executeReorganize() }
                } label: {
                    Label("Reorganize", systemImage: "folder.badge.gearshape")
                        .frame(minWidth: 120)
                }
                .buttonStyle(.borderedProminent)
                .controlSize(.large)
                .keyboardShortcut(.defaultAction)
                .disabled(!appState.canExecuteReorganize)
                .help(pending > 0
                      ? "Assign a camera to every card flagged for review first"
                      : appState.reorgJobNameIsStale
                        ? "The job name changed: press Update Preview (or Return in the field) to see the new destination first"
                        : "Move folders into the standard structure")
            }
        }
        .padding(.horizontal, Spacing.lg)
        .padding(.vertical, Spacing.md)
        .background(.thinMaterial)
        .overlay(Divider(), alignment: .top)
    }

    private func hasReviewItems(_ plan: ReorgPlanResult) -> Bool {
        !(plan.needsReview ?? []).isEmpty || !(plan.blocked ?? []).isEmpty
    }

    /// Date / media groups of the plan's moves, so the tree re-expands when
    /// a new group appears even if the move count stays the same.
    private func groupKey(_ plan: ReorgPlanResult?) -> [String] {
        guard let plan else { return [] }
        return Set(plan.moves.map { "\($0.date)|\($0.mediaType)" }).sorted()
    }

    /// Clock-reset warnings for cards this plan actually moves (a blocked or
    /// in-place card has nothing to re-date here).
    private func clockResetWarnings(_ plan: ReorgPlanResult) -> [ReorgDateWarning] {
        let sources = Set(plan.moves.map { normalizedPath($0.source) })
        return plan.dateWarnings.filter { sources.contains(normalizedPath($0.source)) }
    }

    /// plan.warnings without the clock-reset lines the ClockResetCard already
    /// shows, so the same advice isn't stacked in two amber boxes.
    private func warningsExcludingClockResets(_ plan: ReorgPlanResult,
                                              shown: [ReorgDateWarning]) -> [String] {
        guard !shown.isEmpty else { return plan.warnings }
        let cardIds = shown.map { "Card '\($0.cardId)'" }
        return plan.warnings.filter { line in
            !(line.contains("clock may be reset") && cardIds.contains { line.hasPrefix($0) })
        }
    }

    /// The raw "needs review" / "BLOCKED" lines are already shown, one row
    /// per card, in the Needs Review card; don't repeat them as warnings.
    private func warningsExcludingReviewLines(_ plan: ReorgPlanResult, lines: [String]) -> [String] {
        guard hasReviewItems(plan) else { return lines }
        return lines.filter { line in
            !line.hasPrefix("BLOCKED") && !line.contains("needs review before it can be reorganized")
        }
    }

    private func normalizedPath(_ path: String) -> String {
        URL(fileURLWithPath: path).standardizedFileURL.path
    }

    private func defaultExpansion(plan: ReorgPlanResult) -> Set<String> {
        // Expand dates + categories by default; collapse models & reels.
        var ids: Set<String> = []
        let tree = buildTree(from: plan)
        for date in tree {
            ids.insert("date_\(date.id)")
            for category in date.categories {
                ids.insert(category.id)
            }
        }
        return ids
    }
}

// MARK: - Plan changed

/// Shown when execute rebuilt the plan (assignments changed) and it differs
/// from the preview the user saw.
private struct ReplanBanner: View {
    let dismiss: () -> Void

    var body: some View {
        HStack(alignment: .top, spacing: Spacing.sm) {
            Image(systemName: "info.circle.fill")
                .foregroundStyle(.orange)
            Text("The plan changed since your preview — review the updated moves before organizing.")
                .font(.callout)
                .fixedSize(horizontal: false, vertical: true)
            Spacer(minLength: Spacing.sm)
            Button {
                dismiss()
            } label: {
                Image(systemName: "xmark")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            .buttonStyle(.borderless)
            .help("Dismiss")
        }
        .padding(Spacing.md)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Color.orange.opacity(0.10), in: RoundedRectangle(cornerRadius: Radius.md, style: .continuous))
        .overlay(RoundedRectangle(cornerRadius: Radius.md, style: .continuous)
            .strokeBorder(Color.orange.opacity(0.35), lineWidth: 0.5))
    }
}

// MARK: - Job Name

private struct JobNameCard: View {
    @Environment(AppState.self) private var appState
    let rootPath: String

    private var template: ReorgFolderTemplate {
        ReorgFolderTemplate(rawValue: appState.reorgFolderTemplate) ?? .standard
    }

    private var templateBinding: Binding<String> {
        Binding(
            get: { appState.reorgFolderTemplate },
            set: { newValue in
                guard newValue != appState.reorgFolderTemplate else { return }
                appState.reorgFolderTemplate = newValue
                Task { await appState.buildReorgPlan(jobName: appState.reorgJobName) }
            }
        )
    }

    private var updatePreviewButton: some View {
        Button("Update Preview") {
            Task { await appState.buildReorgPlan(jobName: appState.reorgJobName) }
        }
        .disabled(appState.reorgJobNameProblem != nil || appState.isBuildingReorgPlan)
    }

    var body: some View {
        @Bindable var state = appState
        SectionCard(title: "Destination", symbol: "folder.badge.gearshape") {
            VStack(alignment: .leading, spacing: Spacing.md) {
                LabeledContent("Folder layout") {
                    Picker("Folder layout", selection: templateBinding) {
                        ForEach(ReorgFolderTemplate.allCases) { option in
                            Text("\(option.title)  —  \(option.pathHint)").tag(option.rawValue)
                        }
                    }
                    .labelsHidden()
                    .fixedSize()
                }

                LabeledContent("Job name") {
                    HStack(spacing: Spacing.sm) {
                        TextField("Job name", text: $state.reorgJobName)
                            .textFieldStyle(.roundedBorder)
                            .labelsHidden()
                            .onSubmit {
                                guard appState.reorgJobNameProblem == nil else { return }
                                Task { await appState.buildReorgPlan(jobName: appState.reorgJobName) }
                            }

                        if appState.reorgJobNameIsStale {
                            updatePreviewButton.buttonStyle(.borderedProminent)
                        } else {
                            updatePreviewButton.buttonStyle(.bordered)
                        }
                    }
                }
                .disabled(!template.usesJobName)
                .opacity(template.usesJobName ? 1 : 0.45)

                if template.usesJobName, let problem = appState.reorgJobNameProblem {
                    Label(problem, systemImage: "exclamationmark.triangle.fill")
                        .font(.caption)
                        .foregroundStyle(.red)
                } else if template.usesJobName && appState.reorgJobNameIsStale {
                    Label("Press Update Preview (or Return) to see where the new job name puts the folders.",
                          systemImage: "arrow.clockwise.circle")
                        .font(.caption)
                        .foregroundStyle(.orange)
                } else {
                    Text(template.usesJobName
                         ? "Folders are created as \(template.pathHint)."
                         : "Date folders are created directly in the scanned folder, with no job folder.")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }

                LabeledContent("Into") {
                    Text(Format.path(rootPath))
                        .font(.callout)
                        .lineLimit(1)
                        .truncationMode(.head)
                        .textSelection(.enabled)
                        .help(rootPath)
                }
            }
        }
    }
}

// MARK: - Conflicts

private struct ConflictsCard: View {
    let conflicts: [ReorgConflictInfo]

    private var renamedReports: [ReorgConflictInfo] {
        conflicts.filter { $0.conflictType == "duplicate_report" }
    }
    private var blockedCollisions: [ReorgConflictInfo] {
        conflicts.filter { $0.conflictType != "duplicate_report" }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: Spacing.md) {
            if !blockedCollisions.isEmpty {
                SectionCard(
                    title: "Blocked Destination Collisions",
                    symbol: "hand.raised",
                    tone: .red,
                    trailing: "\(blockedCollisions.count)"
                ) {
                    VStack(alignment: .leading, spacing: Spacing.sm) {
                        Text("More than one card would land in the same folder, so those cards are held back and won't move. Resolve them under Needs Review (label the camera, set a date, or keep the offloads separate). Nothing is ever overwritten.")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                        conflictList(blockedCollisions, symbol: "exclamationmark.octagon.fill", tint: .red)
                    }
                }
            }
            if !renamedReports.isEmpty {
                SectionCard(
                    title: "Report Folders Renamed",
                    symbol: "doc.on.doc",
                    tone: .secondary,
                    trailing: "\(renamedReports.count)"
                ) {
                    VStack(alignment: .leading, spacing: Spacing.sm) {
                        Text("These DIT report folders share a name, so a numbered suffix was added to keep each one. Camera media is never auto-renamed.")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                        conflictList(renamedReports, symbol: "doc.on.doc", tint: .secondary)
                    }
                }
            }
        }
    }

    private func conflictList(_ items: [ReorgConflictInfo], symbol: String, tint: Color) -> some View {
        VStack(spacing: 0) {
            ForEach(Array(items.enumerated()), id: \.element.id) { index, conflict in
                HStack(spacing: Spacing.sm) {
                    Image(systemName: symbol)
                        .foregroundStyle(tint)
                    VStack(alignment: .leading, spacing: 2) {
                        Text(URL(fileURLWithPath: conflict.destination).lastPathComponent)
                            .font(.body)
                            .fontWeight(.medium)
                        Text(conflictTypeLabel(conflict.conflictType))
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    }
                    Spacer()
                    Text(Format.plural(conflict.moveIndices.count, "folder"))
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .monospacedDigit()
                }
                .padding(.vertical, Spacing.xs)
                .help(conflict.destination)
                if index < items.count - 1 {
                    Divider()
                }
            }
        }
    }

    private func conflictTypeLabel(_ type: String) -> String {
        switch type {
        case "duplicate_card": return "Two cards share this destination"
        case "cross_type": return "Different media types share this destination"
        case "duplicate_report": return "Report folder name reused"
        default: return type.replacingOccurrences(of: "_", with: " ").capitalized
        }
    }
}

// MARK: - Camera clock reset

/// Cards whose clip dates look like a reset camera clock, each with a
/// one-click fix to the date of the folder it was offloaded into.
private struct ClockResetCard: View {
    @Environment(AppState.self) private var appState
    let warnings: [ReorgDateWarning]

    private static let rowHeight: CGFloat = 34

    var body: some View {
        VStack(alignment: .leading, spacing: Spacing.sm) {
            HStack(spacing: Spacing.xs) {
                Image(systemName: "clock.badge.exclamationmark")
                    .foregroundStyle(.orange)
                Text("Camera Clock Reset Detected")
                    .font(.headline)
                Spacer()
                if warnings.count > 1 {
                    Button("Fix All (\(warnings.count))") {
                        apply(warnings)
                    }
                    .controlSize(.small)
                    .disabled(appState.isBuildingReorgPlan)
                    .help("Use the folder date for every card listed here")
                }
            }
            Text("These clips are dated far from the folder they were offloaded into. The camera's clock was probably reset, so the folder date is suggested.")
                .font(.caption)
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)

            ScrollView {
                VStack(spacing: 0) {
                    ForEach(Array(warnings.enumerated()), id: \.element.id) { index, warning in
                        row(warning)
                            .frame(height: Self.rowHeight)
                        if index < warnings.count - 1 { Divider() }
                    }
                }
            }
            .frame(height: min(CGFloat(warnings.count), 4) * Self.rowHeight + 2)
            .scrollBounceBehavior(.basedOnSize)
        }
        .padding(Spacing.md)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Color.orange.opacity(0.08), in: RoundedRectangle(cornerRadius: Radius.md, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: Radius.md, style: .continuous)
                .strokeBorder(Color.orange.opacity(0.35), lineWidth: 0.5)
        )
    }

    private func row(_ warning: ReorgDateWarning) -> some View {
        let label = [warning.cameraLabel, warning.cardId].filter { !$0.isEmpty }.joined(separator: " · ")
        return HStack(spacing: Spacing.sm) {
            Text(label.isEmpty ? URL(fileURLWithPath: warning.source).lastPathComponent : label)
                .font(.callout.weight(.medium))
                .lineLimit(1)
                .truncationMode(.middle)
                .layoutPriority(1)
            Spacer(minLength: Spacing.xs)
            HStack(spacing: 4) {
                Text(dashedDate(warning.detectedDate))
                    .foregroundStyle(.secondary)
                    .strikethrough(true, color: .secondary)
                Image(systemName: "arrow.right")
                    .font(.caption2)
                    .foregroundStyle(.tertiary)
                Text(dashedDate(warning.suggestedDate))
            }
            .font(.caption)
            .monospacedDigit()
            .lineLimit(1)
            .fixedSize()
            Button("Apply") {
                apply([warning])
            }
            .controlSize(.small)
            .fixedSize()
            .help("Use \(dashedDate(warning.suggestedDate)) as this card's shoot date")
            .disabled(warning.suggestedDate.isEmpty || appState.isBuildingReorgPlan)
        }
        .help(warning.reason.isEmpty ? warning.source : "\(warning.reason)\n\(warning.source)")
    }

    private func apply(_ items: [ReorgDateWarning]) {
        var overrides: [String: String] = [:]
        for item in items where !item.suggestedDate.isEmpty {
            overrides[item.source] = item.suggestedDate
        }
        Task { await appState.applyDateOverrides(overrides) }
    }
}

/// "20261028" → "2026-10-28" (anything else unchanged).
private func dashedDate(_ date: String) -> String {
    guard date.count == 8, date.allSatisfy(\.isNumber) else { return date }
    let y = date.prefix(4), m = date.dropFirst(4).prefix(2), d = date.suffix(2)
    return "\(y)-\(m)-\(d)"
}

// MARK: - Issues list (warnings)

private struct IssuesListCard: View {
    let title: String
    let symbol: String
    let tone: Color
    let items: [String]

    var body: some View {
        SectionCard(title: title, symbol: symbol, tone: tone, trailing: "\(items.count)") {
            VStack(alignment: .leading, spacing: Spacing.sm) {
                ForEach(items, id: \.self) { item in
                    HStack(alignment: .top, spacing: Spacing.sm) {
                        Image(systemName: "circle.fill")
                            .font(.system(size: 5))
                            .foregroundStyle(tone)
                            .padding(.top, 7)
                        Text(item)
                            .fixedSize(horizontal: false, vertical: true)
                        Spacer(minLength: 0)
                    }
                }
            }
        }
    }
}

// MARK: - Preview

private struct PreviewCard: View {
    let plan: ReorgPlanResult
    @Binding var expandedIds: Set<String>

    private var tree: [DateGroup] { buildTree(from: plan) }

    private var allInPlace: Bool {
        plan.moves.isEmpty && (plan.blocked ?? []).isEmpty
            && (plan.needsReview ?? []).isEmpty && plan.alreadyOrganizedCount > 0
    }

    private var allIds: Set<String> {
        var ids: Set<String> = []
        for date in tree {
            ids.insert("date_\(date.id)")
            for category in date.categories {
                ids.insert(category.id)
                for model in category.models {
                    ids.insert(model.id)
                }
            }
        }
        return ids
    }

    var body: some View {
        VStack(alignment: .leading, spacing: Spacing.sm) {
            HStack(spacing: Spacing.xs) {
                Image(systemName: "folder.badge.plus")
                    .foregroundStyle(.secondary)
                Text("Preview")
                    .font(.headline)
                if plan.alreadyOrganizedCount > 0 {
                    Chip(text: "\(plan.alreadyOrganizedCount) already in place",
                         symbol: "checkmark.circle.fill", tone: .success, monospacedDigits: true)
                        .help("These folders are already at their planned destination, so they won't move.")
                }
                Spacer()
                if !plan.moves.isEmpty {
                Button("Expand All") { expandedIds = allIds }
                    .buttonStyle(.borderless)
                    .controlSize(.small)
                Button("Collapse All") { expandedIds = [] }
                    .buttonStyle(.borderless)
                    .controlSize(.small)
                }
            }

            if allInPlace {
                HStack(spacing: Spacing.sm) {
                    Image(systemName: "checkmark.seal.fill")
                        .font(.title2)
                        .foregroundStyle(.green)
                    VStack(alignment: .leading, spacing: 2) {
                        Text("All \(Format.plural(plan.alreadyOrganizedCount, "folder")) \(plan.alreadyOrganizedCount == 1 ? "is" : "are") already organized")
                            .font(.body.weight(.medium))
                        Text("Every card, audio and photo folder is already where this layout puts it.")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                    Spacer(minLength: 0)
                }
                .padding(.vertical, Spacing.sm)
            } else {
                VStack(alignment: .leading, spacing: 2) {
                    ForEach(tree) { date in
                        DateSection(
                            date: date,
                            expandedIds: $expandedIds
                        )
                    }
                }
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .cardStyle()
    }
}

private struct DateSection: View {
    let date: DateGroup
    @Binding var expandedIds: Set<String>

    private var id: String { "date_\(date.id)" }
    private var isExpanded: Bool {
        get { expandedIds.contains(id) }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            DisclosureHeader(
                title: date.date,
                symbol: "calendar",
                trailing: Format.plural(totalFiles, "file"),
                expanded: expandedIds.contains(id),
                toggle: { toggle() }
            )
            .font(.headline)

            if expandedIds.contains(id) {
                VStack(alignment: .leading, spacing: 2) {
                    ForEach(date.categories) { category in
                        CategorySection(category: category, expandedIds: $expandedIds)
                    }
                }
                .padding(.leading, Spacing.md)
            }
        }
    }

    private var totalFiles: Int {
        date.categories.flatMap(\.models).flatMap(\.reels).reduce(0) { $0 + $1.fileCount }
    }

    private func toggle() {
        if expandedIds.contains(id) { expandedIds.remove(id) } else { expandedIds.insert(id) }
    }
}

private struct CategorySection: View {
    let category: CategoryNode
    @Binding var expandedIds: Set<String>

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            DisclosureHeader(
                title: category.name,
                symbol: category.icon,
                trailing: Format.plural(category.models.count, "model"),
                expanded: expandedIds.contains(category.id),
                toggle: { toggle() }
            )

            if expandedIds.contains(category.id) {
                VStack(alignment: .leading, spacing: 2) {
                    ForEach(category.models) { model in
                        ModelSection(model: model, expandedIds: $expandedIds)
                    }
                }
                .padding(.leading, Spacing.md)
            }
        }
    }

    private func toggle() {
        if expandedIds.contains(category.id) { expandedIds.remove(category.id) } else { expandedIds.insert(category.id) }
    }
}

private struct ModelSection: View {
    let model: ModelNode
    @Binding var expandedIds: Set<String>

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            DisclosureHeader(
                title: model.name,
                symbol: model.icon,
                trailing: Format.plural(model.reels.count, "reel"),
                expanded: expandedIds.contains(model.id),
                toggle: { toggle() }
            )

            if expandedIds.contains(model.id) {
                VStack(alignment: .leading, spacing: 2) {
                    ForEach(model.reels) { reel in
                        ReelRow(reel: reel)
                    }
                }
            }
        }
    }

    private func toggle() {
        if expandedIds.contains(model.id) { expandedIds.remove(model.id) } else { expandedIds.insert(model.id) }
    }
}

// MARK: - Reel row with inline override

private struct ReelRow: View {
    @Environment(AppState.self) private var appState
    let reel: ReelNode
    @State private var showEditor = false

    /// The source a label/date override is keyed by. Video moves must be a
    /// scanned card (companion _Reports / in-camera proxy folders follow their
    /// card); audio/photo folders take overrides by their own source path.
    private var editableSource: String? {
        guard reel.sources.count == 1, let source = reel.sources.first else { return nil }
        if reel.mediaType == "video" {
            return appState.cards.contains { $0.assignmentKey == source } ? source : nil
        }
        return source
    }

    private var isOverridden: Bool {
        guard let source = editableSource else { return false }
        return appState.hasOverride(source: source)
    }

    var body: some View {
        HStack(spacing: Spacing.xs) {
            Image(systemName: "sdcard")
                .font(.caption)
                .foregroundStyle(.secondary)
                .frame(width: 16)
            Text(reel.name)
                .font(.callout)
            if isOverridden {
                Chip(text: "Edited", symbol: "pencil", tone: .accent)
            }
            Spacer()
            Text(Format.plural(reel.fileCount, "file"))
                .font(.caption)
                .foregroundStyle(.secondary)
                .monospacedDigit()
            if let source = editableSource {
                Button {
                    showEditor = true
                } label: {
                    Image(systemName: "pencil.circle")
                        .foregroundStyle(isOverridden ? Color.accentColor : .secondary)
                }
                .buttonStyle(.borderless)
                .help("Override camera label or shoot date")
                .popover(isPresented: $showEditor, arrowEdge: .trailing) {
                    MoveOverridePopover(
                        source: source,
                        detectedLabel: reel.cameraModel,
                        detectedDate: reel.date,
                        mediaType: reel.mediaType
                    ) { showEditor = false }
                }
            }
        }
        .padding(.vertical, 3)
        .padding(.leading, Spacing.lg)
        .help(reel.sources.count == 1
              ? "From \(reel.sources[0])"
              : "From:\n" + reel.sources.joined(separator: "\n"))
    }
}

/// Override the camera/recorder label and/or the shoot date for one move.
/// Saving rebuilds the preview plan right away.
struct MoveOverridePopover: View {
    @Environment(AppState.self) private var appState
    let source: String
    let detectedLabel: String
    let detectedDate: String
    let mediaType: String
    let close: () -> Void

    @State private var label = ""
    @State private var date = ""

    private var labelTitle: String { mediaType == "audio" ? "Recorder" : "Camera" }

    private var normalizedDate: String {
        date.trimmingCharacters(in: .whitespaces).replacingOccurrences(of: "-", with: "")
    }

    private var dateProblem: String? {
        let d = normalizedDate
        if d.isEmpty { return nil }
        if d.count != 8 || !d.allSatisfy(\.isNumber) { return "Use YYYYMMDD, e.g. 20260314." }
        return nil
    }

    private var hasExisting: Bool { appState.hasOverride(source: source) }

    var body: some View {
        VStack(alignment: .leading, spacing: Spacing.md) {
            VStack(alignment: .leading, spacing: 2) {
                Text("Override \(URL(fileURLWithPath: source).lastPathComponent)")
                    .font(.headline)
                Text(relativePath(source))
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
                    .truncationMode(.head)
            }

            Grid(alignment: .leading, horizontalSpacing: Spacing.sm, verticalSpacing: Spacing.sm) {
                GridRow {
                    Text(labelTitle).foregroundStyle(.secondary)
                    TextField(detectedLabel.isEmpty ? "Model" : detectedLabel, text: $label)
                        .textFieldStyle(.roundedBorder)
                        .frame(width: 200)
                }
                GridRow {
                    Text("Shoot date").foregroundStyle(.secondary)
                    TextField(detectedDate.isEmpty ? "YYYYMMDD" : detectedDate, text: $date)
                        .textFieldStyle(.roundedBorder)
                        .frame(width: 200)
                        .monospacedDigit()
                }
            }
            .font(.callout)

            if let problem = dateProblem {
                Text(problem)
                    .font(.caption)
                    .foregroundStyle(.red)
            } else {
                Text("Leave a field empty to keep the detected value.")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }

            HStack {
                if hasExisting {
                    Button("Reset Override", role: .destructive) {
                        appState.assignCamera(source: source, label: "")
                        appState.setDateOverride(source: source, date: "")
                        rebuildAndClose()
                    }
                }
                Spacer()
                Button("Cancel", action: close)
                    .keyboardShortcut(.cancelAction)
                Button("Apply") {
                    appState.assignCamera(source: source, label: label)
                    appState.setDateOverride(source: source, date: normalizedDate)
                    rebuildAndClose()
                }
                .keyboardShortcut(.defaultAction)
                .disabled(dateProblem != nil)
            }
        }
        .padding(Spacing.lg)
        .frame(width: 340)
        .onAppear {
            label = appState.cameraAssignments[source] ?? ""
            date = appState.reorgDateOverrides[source] ?? ""
        }
    }

    private func rebuildAndClose() {
        close()
        Task { await appState.buildReorgPlan(jobName: appState.reorgJobName) }
    }
}

private struct DisclosureHeader: View {
    let title: String
    let symbol: String
    let trailing: String?
    let expanded: Bool
    let toggle: () -> Void

    var body: some View {
        Button(action: toggle) {
            HStack(spacing: Spacing.xs) {
                Image(systemName: "chevron.right")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .rotationEffect(.degrees(expanded ? 90 : 0))
                    .frame(width: 12)
                Image(systemName: symbol)
                    .foregroundStyle(.secondary)
                    .frame(width: 18)
                Text(title)
                Spacer()
                if let trailing {
                    Text(trailing)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .monospacedDigit()
                }
            }
            .contentShape(Rectangle())
            .padding(.vertical, 3)
        }
        .buttonStyle(.plain)
        .animation(.easeInOut(duration: 0.15), value: expanded)
    }
}

// MARK: - Tree Data Structures

struct DateGroup: Identifiable {
    let id: String
    let date: String
    let categories: [CategoryNode]
}

struct CategoryNode: Identifiable {
    let id: String
    let name: String
    let icon: String
    let models: [ModelNode]
}

struct ModelNode: Identifiable {
    let id: String
    let name: String
    let icon: String
    let reels: [ReelNode]
}

struct ReelNode: Identifiable {
    let id: String
    let name: String
    let fileCount: Int
    /// Source folder(s) moved to this destination (usually one).
    var sources: [String] = []
    var mediaType: String = "video"
    var cameraModel: String = ""
    var date: String = ""
}

private func reelNodes(from moves: [ReorgMoveInfo], idPrefix: String) -> [ReelNode] {
    var reels: [ReelNode] = []
    var seen: [String: Int] = [:]

    for move in moves.sorted(by: { $0.destination < $1.destination }) {
        let destName = URL(fileURLWithPath: move.destination).lastPathComponent
        if let idx = seen[destName] {
            reels[idx] = ReelNode(
                id: reels[idx].id, name: destName,
                fileCount: reels[idx].fileCount + move.fileCount,
                sources: reels[idx].sources + [move.source],
                mediaType: move.mediaType, cameraModel: move.cameraModel, date: move.date
            )
        } else {
            seen[destName] = reels.count
            reels.append(ReelNode(
                id: "\(idPrefix)_\(destName)", name: destName, fileCount: move.fileCount,
                sources: [move.source], mediaType: move.mediaType,
                cameraModel: move.cameraModel, date: move.date
            ))
        }
    }

    return reels
}

func buildTree(from plan: ReorgPlanResult) -> [DateGroup] {
    let byDate = Dictionary(grouping: plan.moves, by: \.date)

    return byDate.keys.sorted().map { date in
        let moves = byDate[date]!

        let videoMoves = moves.filter { $0.mediaType == "video" }
        let audioMoves = moves.filter { $0.mediaType == "audio" }
        let photoMoves = moves.filter { $0.mediaType == "photo" }

        var categories: [CategoryNode] = []

        if !videoMoves.isEmpty {
            let byModel = Dictionary(grouping: videoMoves, by: \.cameraModel)
            let models = byModel.keys.sorted().map { model in
                ModelNode(
                    id: "\(date)_Videos_\(model)",
                    name: model,
                    icon: "camera",
                    reels: reelNodes(from: byModel[model]!, idPrefix: "\(date)_Videos_\(model)")
                )
            }
            categories.append(CategoryNode(id: "\(date)_Videos", name: "Videos", icon: "video", models: models))
        }

        if !audioMoves.isEmpty {
            let byModel = Dictionary(grouping: audioMoves, by: \.cameraModel)
            let models = byModel.keys.sorted().map { model in
                ModelNode(
                    id: "\(date)_Audio_\(model)",
                    name: model,
                    icon: "waveform",
                    reels: reelNodes(from: byModel[model]!, idPrefix: "\(date)_Audio_\(model)")
                )
            }
            categories.append(CategoryNode(id: "\(date)_Audio", name: "Audio", icon: "speaker.wave.2", models: models))
        }

        if !photoMoves.isEmpty {
            let byModel = Dictionary(grouping: photoMoves, by: \.cameraModel)
            let models = byModel.keys.sorted().map { model in
                ModelNode(
                    id: "\(date)_Photos_\(model)",
                    name: model,
                    icon: "camera",
                    reels: reelNodes(from: byModel[model]!, idPrefix: "\(date)_Photos_\(model)")
                )
            }
            categories.append(CategoryNode(id: "\(date)_Photos", name: "Photos", icon: "photo", models: models))
        }

        return DateGroup(id: date, date: formatDate(date), categories: categories)
    }
}

private func formatDate(_ date: String) -> String {
    guard date.count == 8,
          let year = Int(date.prefix(4)),
          let month = Int(date.dropFirst(4).prefix(2)),
          let day = Int(date.suffix(2)) else {
        // "Unknown_Date" → "Unknown Date"
        return date.replacingOccurrences(of: "_", with: " ")
    }
    let monthNames = ["", "Jan", "Feb", "Mar", "Apr", "May", "Jun",
                      "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    let monthName = month >= 1 && month <= 12 ? monthNames[month] : "\(month)"
    return "\(monthName) \(day), \(year)"
}

// MARK: - Reorganize Progress View

struct ReorganizeProgressView: View {
    @Environment(AppState.self) private var appState

    var body: some View {
        VStack {
            Spacer()
            VStack(alignment: .leading, spacing: Spacing.md) {
                HStack(spacing: Spacing.md) {
                    Image(systemName: "folder.badge.gearshape")
                        .font(.system(size: 36))
                        .foregroundStyle(.tint)
                        .symbolRenderingMode(.hierarchical)

                    VStack(alignment: .leading, spacing: 2) {
                        Text(appState.isUndoingReorg ? "Undoing Reorganization" : "Reorganizing Footage")
                            .font(.title3)
                            .fontWeight(.semibold)
                        Text(appState.reorgMessage.isEmpty ? "Preparing…" : appState.reorgMessage)
                            .font(.subheadline)
                            .foregroundStyle(.secondary)
                            .lineLimit(1)
                            .truncationMode(.middle)
                    }

                    Spacer()

                    Text("\(appState.reorgProgress)%")
                        .font(.system(.largeTitle, design: .rounded))
                        .fontWeight(.bold)
                        .monospacedDigit()
                        .foregroundStyle(.tint)
                }

                ProgressView(value: Double(appState.reorgProgress), total: 100)
                    .progressViewStyle(.linear)

                HStack {
                    Text("Folders are moved one at a time; a stop takes effect after the current one.")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                    Spacer(minLength: Spacing.sm)
                    Button(role: .destructive) {
                        Task { await appState.cancelReorganize() }
                    } label: {
                        Text(appState.reorgCancelRequested ? "Stopping…" : "Cancel")
                            .frame(minWidth: 70)
                    }
                    .disabled(appState.reorgCancelRequested)
                    .help(appState.isUndoingReorg
                          ? "Stop undoing after the current folder. The log keeps track, so you can undo the rest later."
                          : "Stop after the current folder. Everything moved so far can still be undone.")
                }
            }
            .cardStyle()

            Spacer()
        }
        .padding(Spacing.lg)
    }
}

// MARK: - Reorganize Complete View

struct ReorganizeCompleteView: View {
    @Environment(AppState.self) private var appState
    @State private var showUndoConfirm = false

    /// The finished operation was an undo (that ended with errors; a clean
    /// undo rescans the folder instead of landing here).
    private var wasUndo: Bool { appState.isUndoingReorg }

    var body: some View {
        Group {
            if let result = appState.reorgResult {
                content(result: result)
            } else {
                ContentUnavailableView("No result", systemImage: "folder")
            }
        }
    }

    @ViewBuilder
    private func content(result: ReorgExecuteResult) -> some View {
        ScrollView {
            VStack(spacing: Spacing.lg) {
                banner(result: result)

                if !result.errors.isEmpty {
                    IssuesListCard(
                        title: "Errors",
                        symbol: "xmark.octagon",
                        tone: .red,
                        items: result.errors
                    )
                }
            }
            .padding(Spacing.lg)
        }
        .safeAreaInset(edge: .bottom, spacing: 0) {
            actionBar(result: result)
        }
    }

    private func banner(result: ReorgExecuteResult) -> some View {
        let stopped = appState.reorgCancelRequested || result.cancelled == true
        let symbol = stopped ? "stop.circle.fill"
            : (result.success ? "checkmark.seal.fill" : "exclamationmark.triangle.fill")
        let color: Color = result.success && !stopped ? .green : .orange
        let title: String
        if wasUndo {
            title = stopped ? "Undo Stopped" : (result.success ? "Undo Complete" : "Undo Completed with Errors")
        } else {
            title = stopped ? "Reorganization Stopped"
                : (result.success ? "Reorganization Complete" : "Reorganization Completed with Errors")
        }
        let counts = "\(result.movesCompleted) of \(Format.plural(result.totalMoves, "folder")) "
            + (wasUndo ? "moved back" : "moved")

        return HStack(spacing: Spacing.md) {
            Image(systemName: symbol)
                .font(.system(size: 36))
                .foregroundStyle(color)
                .symbolRenderingMode(.hierarchical)

            VStack(alignment: .leading, spacing: 2) {
                Text(title)
                    .font(.title2)
                    .fontWeight(.semibold)
                Text(counts)
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
                    .monospacedDigit()
                if wasUndo, !appState.reorgMessage.isEmpty {
                    Text(appState.reorgMessage)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
            }

            Spacer()
        }
        .cardStyle()
    }

    private func actionBar(result: ReorgExecuteResult) -> some View {
        HStack(spacing: Spacing.sm) {
            if let logPath = result.logPath {
                Button {
                    NSWorkspace.shared.selectFile(logPath, inFileViewerRootedAtPath: "")
                } label: {
                    Label("Show Log", systemImage: "doc.text")
                }
                .buttonStyle(.bordered)
                .controlSize(.large)

                Button {
                    showUndoConfirm = true
                } label: {
                    Label(wasUndo ? "Retry Undo" : "Undo", systemImage: "arrow.uturn.backward")
                }
                .buttonStyle(.bordered)
                .controlSize(.large)
                .tint(.orange)
                .confirmationDialog(
                    wasUndo ? "Try the undo again?" : "Undo this reorganization?",
                    isPresented: $showUndoConfirm,
                    titleVisibility: .visible
                ) {
                    Button(wasUndo ? "Retry Undo" : "Undo Reorganization", role: .destructive) {
                        Task { await appState.undoReorganize(logPath: logPath) }
                    }
                    Button("Cancel", role: .cancel) {}
                } message: {
                    Text(wasUndo
                         ? "Folders that are still moved will go back where they were. Nothing is overwritten."
                         : "\(Format.plural(result.movesCompleted, "folder")) will move back to where they were.")
                }
            }

            Spacer()

            Button("Open Another Folder…") {
                appState.chooseFolderAndScan()
            }
            .buttonStyle(.bordered)
            .controlSize(.large)

            if wasUndo {
                Button {
                    Task { await appState.rescan() }
                } label: {
                    Label("Rescan Folder", systemImage: "arrow.clockwise")
                        .frame(minWidth: 100)
                }
                .help("Scan \(appState.selectedFolder?.lastPathComponent ?? "the folder") again to see where everything is now")
                .buttonStyle(.borderedProminent)
                .controlSize(.large)
                .keyboardShortcut(.defaultAction)
            } else {
                Button {
                    Task { await appState.continueAfterReorganize() }
                } label: {
                    Label("Continue to Proxy Transcode", systemImage: "arrow.right.circle.fill")
                        .frame(minWidth: 100)
                }
                .help("Rescan the organized folder and continue to proxy transcoding")
                .buttonStyle(.borderedProminent)
                .controlSize(.large)
                .keyboardShortcut(.defaultAction)
            }
        }
        .padding(.horizontal, Spacing.lg)
        .padding(.vertical, Spacing.md)
        .background(.thinMaterial)
        .overlay(Divider(), alignment: .top)
    }
}
