import SwiftUI

struct ScanResultsView: View {
    @Environment(AppState.self) private var appState
    @State private var showReorganize = false
    @State private var showUndoConfirm = false

    /// Group cards by camera type for display
    private var groupedCards: [(cameraType: String, cards: [CardInfo])] {
        let grouped = Dictionary(grouping: appState.cards, by: \.cameraType)
        return grouped
            .sorted { $0.key < $1.key }
            .map { (cameraType: $0.key, cards: $0.value) }
    }

    private var totalClips: Int {
        appState.cards.reduce(0) { $0 + $1.clipCount }
    }

    var body: some View {
        VStack(spacing: 0) {
            // Header
            HStack {
                Button {
                    appState.reset()
                } label: {
                    Label("Back", systemImage: "chevron.left")
                }
                .buttonStyle(.borderless)

                Spacer()

                VStack(alignment: .trailing, spacing: 2) {
                    Text("\(appState.cards.count) cards found")
                        .font(.headline)
                    Text("\(totalClips) total clips")
                        .font(.subheadline)
                        .foregroundStyle(.secondary)
                }
            }
            .padding()

            Divider()

            // Card list
            List {
                ForEach(groupedCards, id: \.cameraType) { group in
                    Section {
                        ForEach(group.cards) { card in
                            CardRow(card: card)
                        }
                    } header: {
                        HStack {
                            Label(displayName(for: group.cameraType), systemImage: "camera")
                                .font(.headline)
                            Spacer()
                            Text("\(group.cards.count) \(group.cards.count == 1 ? "card" : "cards")")
                                .font(.subheadline)
                                .foregroundStyle(.secondary)
                        }
                    }
                }
            }
            .listStyle(.sidebar)

            // Bottom bar
            Divider()
            HStack {
                Button("Reorganize Footage") {
                    Task {
                        await appState.detectJobName()
                        await appState.buildReorgPlan()
                        showReorganize = true
                    }
                }
                .buttonStyle(.bordered)

                if let log = appState.detectedReorgLog {
                    Button("Undo Reorganization") {
                        showUndoConfirm = true
                    }
                    .buttonStyle(.bordered)
                    .confirmationDialog(
                        "Undo previous reorganization?",
                        isPresented: $showUndoConfirm,
                        titleVisibility: .visible
                    ) {
                        Button("Undo", role: .destructive) {
                            Task {
                                await appState.undoReorganize(logPath: log.logPath)
                            }
                        }
                        Button("Cancel", role: .cancel) {}
                    } message: {
                        Text("This will move \(log.moveCount ?? 0) folders back to their original locations.")
                    }
                }

                Spacer()

                Button("Run Preflight") {
                    Task {
                        await appState.runPreflight()
                    }
                }
                .buttonStyle(.borderedProminent)
                .disabled(!appState.resolveConnected)
                .help(appState.resolveConnected ? "Check clips and disk space" : "Connect to DaVinci Resolve first")
            }
            .padding()
            .sheet(isPresented: $showReorganize) {
                ReorganizeView()
                    .environment(appState)
                    .frame(minWidth: 600, minHeight: 500)
            }
        }
    }

    private func displayName(for cameraType: String) -> String {
        cameraType.replacingOccurrences(of: "_", with: " ")
    }
}

struct CardRow: View {
    let card: CardInfo
    @State private var isExpanded = false

    var body: some View {
        DisclosureGroup(isExpanded: $isExpanded) {
            ForEach(card.clips) { clip in
                HStack {
                    Text(clip.filename)
                        .font(.system(.body, design: .monospaced))

                    Spacer()

                    if let res = clip.resolution {
                        Text(res)
                            .font(.caption)
                            .padding(.horizontal, 6)
                            .padding(.vertical, 2)
                            .background(.quaternary)
                            .cornerRadius(4)
                    }

                    if let fps = clip.fps {
                        Text(fpsLabel(fps))
                            .font(.caption)
                            .padding(.horizontal, 6)
                            .padding(.vertical, 2)
                            .background(.quaternary)
                            .cornerRadius(4)
                    }

                    if let ch = clip.audioChannels {
                        Text("\(ch)ch")
                            .font(.caption)
                            .padding(.horizontal, 6)
                            .padding(.vertical, 2)
                            .background(.quaternary)
                            .cornerRadius(4)
                    }
                }
                .padding(.vertical, 1)
            }
        } label: {
            VStack(alignment: .leading, spacing: 4) {
                HStack {
                    VStack(alignment: .leading, spacing: 2) {
                        HStack(spacing: 4) {
                            Text(card.displayLabel)
                                .font(.headline)

                            // Detection confidence indicator
                            if let detection = card.detection {
                                if detection.confidence == "conflicting" {
                                    Image(systemName: "exclamationmark.triangle.fill")
                                        .foregroundStyle(.red)
                                        .font(.caption)
                                        .help("Conflicting detection: \(detection.conflictReason ?? "multiple camera types")")
                                } else if detection.confidence == "inferred" {
                                    Image(systemName: "questionmark.circle.fill")
                                        .foregroundStyle(.orange)
                                        .font(.caption)
                                        .help("Detection inferred — not confirmed by sidecar or metadata")
                                }
                            }
                        }
                        Text(card.cameraLabel)
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    }

                    Spacer()

                    Text("\(card.clipCount) clips")
                        .foregroundStyle(.secondary)

                    // Proxy status badges
                    if let status = card.proxyStatus {
                        switch status {
                        case "complete":
                            Label("Fully Proxied", systemImage: "checkmark.circle.fill")
                                .font(.caption)
                                .foregroundStyle(.green)
                        case "partial":
                            Label("Partial — will re-render", systemImage: "arrow.clockwise.circle.fill")
                                .font(.caption)
                                .foregroundStyle(.orange)
                        default:
                            if card.alreadyProxied {
                                Label("Proxied", systemImage: "checkmark.circle.fill")
                                    .font(.caption)
                                    .foregroundStyle(.green)
                            } else if card.proxiedCount > 0 {
                                Text("\(card.proxiedCount)/\(card.clipCount) proxied")
                                    .font(.caption)
                                    .foregroundStyle(.orange)
                            }
                        }
                    } else if card.alreadyProxied {
                        Label("Proxied", systemImage: "checkmark.circle.fill")
                            .font(.caption)
                            .foregroundStyle(.green)
                    } else if card.proxiedCount > 0 {
                        Text("\(card.proxiedCount)/\(card.clipCount) proxied")
                            .font(.caption)
                            .foregroundStyle(.orange)
                    }
                }

                // Card collision warning
                if let warning = card.collisionWarning {
                    Label(warning, systemImage: "exclamationmark.triangle.fill")
                        .font(.caption2)
                        .foregroundStyle(.orange)
                }
            }
        }
    }

    private func fpsLabel(_ fps: Double) -> String {
        if fps == fps.rounded() {
            return "\(Int(fps))fps"
        }
        return String(format: "%.2ffps", fps)
    }
}
