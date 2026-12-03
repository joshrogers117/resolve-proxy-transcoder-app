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
                        JobNameCard()

                        // Needs-review / blocked cards must be resolved before
                        // reorganizing (Phase 5). Surfaced above the preview.
                        if hasReviewItems(plan) {
                            ReviewAssignmentCard(plan: plan)
                        }

                        if let conflicts = plan.conflicts, !conflicts.isEmpty {
                            ConflictsCard(conflicts: conflicts)
                        }

                        if !plan.warnings.isEmpty {
                            IssuesListCard(
                                title: "Warnings",
                                symbol: "exclamationmark.triangle",
                                tone: .orange,
                                items: plan.warnings
                            )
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
        .onAppear {
            if !treeInitialized, let plan = appState.reorgPlan {
                expandedIds = defaultExpansion(plan: plan)
                treeInitialized = true
            }
        }
        .onChange(of: appState.reorgPlan?.moves.count ?? 0) { _, _ in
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
        }
        .padding(Spacing.md)
    }

    private func footer(plan: ReorgPlanResult) -> some View {
        let pending = appState.pendingReviewCount
        let moveCount = plan.moves.count
        let nothingToMove = moveCount == 0 && pending == 0
        return HStack(spacing: Spacing.sm) {
            if pending > 0 {
                Label(
                    "\(pending) card\(pending == 1 ? "" : "s") need review before reorganizing",
                    systemImage: "exclamationmark.triangle.fill"
                )
                .font(.subheadline)
                .foregroundStyle(.orange)
            } else if nothingToMove {
                Label("Already organized — nothing to move", systemImage: "checkmark.circle")
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
            } else {
                Text("\(moveCount) folder\(moveCount == 1 ? "" : "s") to move")
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
            }

            Spacer()

            Button(nothingToMove ? "Close" : "Skip") {
                dismiss()
            }
            .buttonStyle(.bordered)
            .controlSize(.large)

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

// MARK: - Job Name

private struct JobNameCard: View {
    @Environment(AppState.self) private var appState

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
                                Task { await appState.buildReorgPlan(jobName: appState.reorgJobName) }
                            }

                        Button("Update Preview") {
                            Task { await appState.buildReorgPlan(jobName: appState.reorgJobName) }
                        }
                        .buttonStyle(.bordered)
                    }
                }
                .disabled(!template.usesJobName)
                .opacity(template.usesJobName ? 1 : 0.45)

                Text(template.usesJobName
                     ? "Folders are created as \(template.pathHint)."
                     : "Date folders are created directly in the scanned folder, with no job folder.")
                    .font(.caption)
                    .foregroundStyle(.secondary)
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
                    Text("\(conflict.moveIndices.count) folders")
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
                Spacer()
                Button("Expand All") { expandedIds = allIds }
                    .buttonStyle(.borderless)
                    .controlSize(.small)
                Button("Collapse All") { expandedIds = [] }
                    .buttonStyle(.borderless)
                    .controlSize(.small)
            }

            VStack(alignment: .leading, spacing: 2) {
                ForEach(tree) { date in
                    DateSection(
                        date: date,
                        expandedIds: $expandedIds
                    )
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
                trailing: "\(totalFiles) file\(totalFiles == 1 ? "" : "s")",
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
                trailing: "\(category.models.count) model\(category.models.count == 1 ? "" : "s")",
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
                trailing: "\(model.reels.count) reel\(model.reels.count == 1 ? "" : "s")",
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
            Text("\(reel.fileCount) file\(reel.fileCount == 1 ? "" : "s")")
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
        return date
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
                        Text("Reorganizing Footage")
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
            }
            .cardStyle()
            .frame(maxWidth: 560)

            Spacer()
        }
        .padding(Spacing.xl)
    }
}

// MARK: - Reorganize Complete View

struct ReorganizeCompleteView: View {
    @Environment(AppState.self) private var appState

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
            .padding(Spacing.xl)
            .frame(maxWidth: 720)
            .frame(maxWidth: .infinity)
        }
        .safeAreaInset(edge: .bottom, spacing: 0) {
            actionBar(result: result)
        }
    }

    private func banner(result: ReorgExecuteResult) -> some View {
        let symbol = result.success ? "checkmark.seal.fill" : "exclamationmark.triangle.fill"
        let color: Color = result.success ? .green : .orange
        let title = result.success ? "Reorganization Complete" : "Reorganization Completed with Errors"

        return HStack(spacing: Spacing.md) {
            Image(systemName: symbol)
                .font(.system(size: 36))
                .foregroundStyle(color)
                .symbolRenderingMode(.hierarchical)

            VStack(alignment: .leading, spacing: 2) {
                Text(title)
                    .font(.title2)
                    .fontWeight(.semibold)
                Text("\(result.movesCompleted) of \(result.totalMoves) folders moved")
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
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
                    Task { await appState.undoReorganize() }
                } label: {
                    Label("Undo", systemImage: "arrow.uturn.backward")
                }
                .buttonStyle(.bordered)
                .controlSize(.large)
                .tint(.orange)
            }

            Spacer()

            Button("Start Over") {
                appState.reset()
            }
            .buttonStyle(.bordered)
            .controlSize(.large)

            Button {
                Task { await appState.continueAfterReorganize() }
            } label: {
                Label("Continue to Proxy Transcode", systemImage: "arrow.right.circle.fill")
                    .frame(minWidth: 140)
            }
            .help("Re-scan the organized folder and continue with its cards")
            .buttonStyle(.borderedProminent)
            .controlSize(.large)
            .keyboardShortcut(.defaultAction)
        }
        .padding(.horizontal, Spacing.lg)
        .padding(.vertical, Spacing.md)
        .background(.thinMaterial)
        .overlay(Divider(), alignment: .top)
    }
}
