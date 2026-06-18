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

    var body: some View {
        @Bindable var state = appState
        SectionCard(title: "Job Name", symbol: "folder.badge.gearshape") {
            HStack(spacing: Spacing.sm) {
                TextField("Job name", text: $state.reorgJobName)
                    .textFieldStyle(.roundedBorder)
                    .onSubmit {
                        Task { await appState.buildReorgPlan(jobName: appState.reorgJobName) }
                    }

                Button("Update Preview") {
                    Task { await appState.buildReorgPlan(jobName: appState.reorgJobName) }
                }
                .buttonStyle(.bordered)
            }
        }
    }
}

// MARK: - Conflicts

private struct ConflictsCard: View {
    let conflicts: [ReorgConflictInfo]

    var body: some View {
        SectionCard(
            title: "Auto-Renamed Duplicates",
            symbol: "arrow.triangle.branch",
            tone: .orange,
            trailing: "\(conflicts.count)"
        ) {
            VStack(alignment: .leading, spacing: Spacing.sm) {
                Text("These destination names already existed, so a numbered suffix was added to keep each offload separate. Nothing is overwritten.")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)

                VStack(spacing: 0) {
                    ForEach(Array(conflicts.enumerated()), id: \.element.id) { index, conflict in
                        HStack(spacing: Spacing.sm) {
                            Image(systemName: "arrow.triangle.branch")
                                .foregroundStyle(.orange)
                            VStack(alignment: .leading, spacing: 2) {
                                Text(URL(fileURLWithPath: conflict.destination).lastPathComponent)
                                    .font(.body)
                                    .fontWeight(.medium)
                                Text(conflict.conflictType.replacingOccurrences(of: "_", with: " ").capitalized)
                                    .font(.caption)
                                    .foregroundStyle(.secondary)
                            }
                            Spacer()
                        }
                        .padding(.vertical, Spacing.xs)
                        if index < conflicts.count - 1 {
                            Divider()
                        }
                    }
                }
            }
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
                        HStack(spacing: Spacing.xs) {
                            Image(systemName: "sdcard")
                                .font(.caption)
                                .foregroundStyle(.secondary)
                                .frame(width: 16)
                            Text(reel.name)
                                .font(.callout)
                            Spacer()
                            Text("\(reel.fileCount) file\(reel.fileCount == 1 ? "" : "s")")
                                .font(.caption)
                                .foregroundStyle(.secondary)
                                .monospacedDigit()
                        }
                        .padding(.vertical, 3)
                        .padding(.leading, Spacing.lg)
                    }
                }
            }
        }
    }

    private func toggle() {
        if expandedIds.contains(model.id) { expandedIds.remove(model.id) } else { expandedIds.insert(model.id) }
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
}

private func reelNodes(from moves: [ReorgMoveInfo], idPrefix: String) -> [ReelNode] {
    var reelTotals: [(name: String, fileCount: Int)] = []
    var seen: [String: Int] = [:]

    for move in moves.sorted(by: { $0.destination < $1.destination }) {
        let destName = URL(fileURLWithPath: move.destination).lastPathComponent
        if let idx = seen[destName] {
            reelTotals[idx].fileCount += move.fileCount
        } else {
            seen[destName] = reelTotals.count
            reelTotals.append((name: destName, fileCount: move.fileCount))
        }
    }

    return reelTotals.map { ReelNode(id: "\(idPrefix)_\($0.name)", name: $0.name, fileCount: $0.fileCount) }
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
                if let plan = appState.reorgPlan {
                    appState.selectedFolder = URL(fileURLWithPath: plan.rootPath)
                }
                if let folder = appState.selectedFolder {
                    Task { await appState.scan(folder: folder) }
                }
            } label: {
                Label("Re-scan Organized Footage", systemImage: "arrow.right.circle.fill")
                    .frame(minWidth: 140)
            }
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
