import SwiftUI

struct ReorganizeView: View {
    @Environment(AppState.self) private var appState
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        VStack(spacing: 0) {
            // Header
            HStack {
                Button {
                    dismiss()
                } label: {
                    Label("Back", systemImage: "chevron.left")
                }
                .buttonStyle(.borderless)

                Spacer()

                Text("Reorganize Footage")
                    .font(.headline)
            }
            .padding()

            Divider()

            if let plan = appState.reorgPlan {
                // Job name editor
                jobNameSection

                Divider()

                // Conflicts
                if let conflicts = plan.conflicts, !conflicts.isEmpty {
                    VStack(alignment: .leading, spacing: 8) {
                        Label("\(conflicts.count) destination conflict(s) detected",
                              systemImage: "exclamationmark.triangle.fill")
                            .font(.subheadline)
                            .foregroundStyle(.red)
                        ForEach(conflicts) { conflict in
                            HStack {
                                Image(systemName: "arrow.triangle.merge")
                                    .foregroundStyle(.red)
                                VStack(alignment: .leading, spacing: 2) {
                                    Text(URL(fileURLWithPath: conflict.destination).lastPathComponent)
                                        .font(.caption)
                                        .fontWeight(.medium)
                                    Text("Type: \(conflict.conflictType.replacingOccurrences(of: "_", with: " "))")
                                        .font(.caption2)
                                        .foregroundStyle(.secondary)
                                }
                            }
                        }
                    }
                    .padding(.horizontal)
                    .padding(.vertical, 6)
                    Divider()
                }

                // Warnings
                if !plan.warnings.isEmpty {
                    warningsSection(plan.warnings)
                    Divider()
                }

                // Tree preview
                treePreview(plan)

                // Bottom bar
                Divider()
                HStack {
                    Text("\(plan.moves.count) folders to move")
                        .font(.caption)
                        .foregroundStyle(.secondary)

                    Spacer()

                    Button("Skip") {
                        dismiss()
                    }
                    .buttonStyle(.bordered)

                    Button("Reorganize") {
                        dismiss()
                        Task {
                            await appState.executeReorganize()
                        }
                    }
                    .buttonStyle(.borderedProminent)
                }
                .padding()
            } else {
                ProgressView("Building reorganization plan...")
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            }
        }
    }

    // MARK: - Job Name

    @MainActor
    private var jobNameSection: some View {
        @Bindable var state = appState
        return HStack {
            Label("Job Name", systemImage: "folder.badge.gearshape")
                .font(.subheadline)
                .foregroundStyle(.secondary)

            TextField("Job name", text: $state.reorgJobName)
                .textFieldStyle(.roundedBorder)
                .frame(maxWidth: 400)

            Button("Update Preview") {
                Task {
                    await appState.buildReorgPlan(jobName: appState.reorgJobName)
                }
            }
            .buttonStyle(.bordered)
            .controlSize(.small)
        }
        .padding(.horizontal)
        .padding(.vertical, 8)
    }

    // MARK: - Warnings

    private func warningsSection(_ warnings: [String]) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            ForEach(warnings, id: \.self) { warning in
                Label(warning, systemImage: "exclamationmark.triangle")
                    .font(.caption)
                    .foregroundStyle(.orange)
            }
        }
        .padding(.horizontal)
        .padding(.vertical, 6)
    }

    // MARK: - Tree Preview

    private func treePreview(_ plan: ReorgPlanResult) -> some View {
        let tree = buildTree(from: plan)

        return List {
            ForEach(tree) { dateGroup in
                Section {
                    ForEach(dateGroup.categories) { category in
                        DisclosureGroup {
                            ForEach(category.models) { model in
                                DisclosureGroup {
                                    ForEach(model.reels) { reel in
                                        HStack {
                                            Label(reel.name, systemImage: "sdcard")
                                            Spacer()
                                            Text("\(reel.fileCount) files")
                                                .font(.caption)
                                                .foregroundStyle(.secondary)
                                        }
                                    }
                                } label: {
                                    HStack {
                                        Label(model.name, systemImage: model.icon)
                                        Spacer()
                                        Text("\(model.reels.count) \(model.reels.count == 1 ? "reel" : "reels")")
                                            .font(.caption)
                                            .foregroundStyle(.secondary)
                                    }
                                }
                            }
                        } label: {
                            Label(category.name, systemImage: category.icon)
                                .font(.headline)
                        }
                    }
                } header: {
                    Label(dateGroup.date, systemImage: "calendar")
                        .font(.headline)
                }
            }
        }
        .listStyle(.sidebar)
    }
}

// MARK: - Tree Data Structures

private struct DateGroup: Identifiable {
    let id: String        // raw YYYYMMDD — stable ID for SwiftUI
    let date: String      // formatted display string
    let categories: [CategoryNode]
}

private struct CategoryNode: Identifiable {
    let id: String   // e.g., "20260331_Videos" — unique across dates
    let name: String  // "Videos" or "Audio"
    let icon: String
    let models: [ModelNode]
}

private struct ModelNode: Identifiable {
    let id: String   // e.g., "20260331_Videos_C400"
    let name: String
    let icon: String
    let reels: [ReelNode]
}

private struct ReelNode: Identifiable {
    let id: String   // e.g., "20260331_Videos_C400_A0003"
    let name: String
    let fileCount: Int
}

/// Build reel nodes from moves, merging report folders into their parent card's entry.
/// Uses destination folder name to differentiate duplicate offloads that were auto-suffixed.
private func reelNodes(from moves: [ReorgMoveInfo], idPrefix: String) -> [ReelNode] {
    // Group by destination folder name — this keeps auto-suffixed duplicates separate
    // while still merging report folders into their parent card (same destination base).
    var reelTotals: [(name: String, fileCount: Int)] = []
    var seen: [String: Int] = [:]  // destination folder name → index in reelTotals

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

private func buildTree(from plan: ReorgPlanResult) -> [DateGroup] {
    // Group moves by date
    let byDate = Dictionary(grouping: plan.moves, by: \.date)

    return byDate.keys.sorted().map { date in
        let moves = byDate[date]!

        // Split into video, audio, and photo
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
        VStack(spacing: 20) {
            ProgressView(value: Double(appState.reorgProgress), total: 100)
                .progressViewStyle(.linear)
                .frame(maxWidth: 400)

            Text(appState.reorgMessage)
                .font(.subheadline)
                .foregroundStyle(.secondary)

            Text("\(appState.reorgProgress)%")
                .font(.title2)
                .fontWeight(.semibold)
                .monospacedDigit()
        }
        .padding()
    }
}

// MARK: - Reorganize Complete View

struct ReorganizeCompleteView: View {
    @Environment(AppState.self) private var appState

    var body: some View {
        VStack(spacing: 20) {
            if let result = appState.reorgResult {
                if result.success {
                    Image(systemName: "checkmark.circle.fill")
                        .font(.system(size: 48))
                        .foregroundStyle(.green)

                    Text("Reorganization Complete")
                        .font(.title2)
                        .fontWeight(.semibold)

                    Text("\(result.movesCompleted) of \(result.totalMoves) folders moved successfully")
                        .foregroundStyle(.secondary)
                } else {
                    Image(systemName: "exclamationmark.triangle.fill")
                        .font(.system(size: 48))
                        .foregroundStyle(.orange)

                    Text("Reorganization Completed with Errors")
                        .font(.title2)
                        .fontWeight(.semibold)

                    Text("\(result.movesCompleted) of \(result.totalMoves) folders moved")
                        .foregroundStyle(.secondary)

                    ForEach(result.errors, id: \.self) { error in
                        Text(error)
                            .font(.caption)
                            .foregroundStyle(.red)
                    }
                }

                if let logPath = result.logPath {
                    Button("Show Log in Finder") {
                        NSWorkspace.shared.selectFile(logPath, inFileViewerRootedAtPath: "")
                    }
                    .buttonStyle(.bordered)

                    Button("Undo Reorganization") {
                        Task {
                            await appState.undoReorganize()
                        }
                    }
                    .buttonStyle(.bordered)
                    .foregroundStyle(.orange)
                }
            }

            HStack {
                Button("Start Over") {
                    appState.reset()
                }
                .buttonStyle(.bordered)

                Button("Continue to Scan") {
                    // Re-scan the reorganized folder
                    if let folder = appState.selectedFolder {
                        Task {
                            // Update selected folder to the new reorganized root
                            if let plan = appState.reorgPlan {
                                appState.selectedFolder = URL(fileURLWithPath: plan.rootPath)
                            }
                            await appState.scan(folder: appState.selectedFolder ?? folder)
                        }
                    }
                }
                .buttonStyle(.borderedProminent)
            }
        }
        .padding()
    }
}

