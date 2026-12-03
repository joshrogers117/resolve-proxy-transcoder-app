import SwiftUI

struct ScanResultsView: View {
    @Environment(AppState.self) private var appState
    @State private var selectedCardId: CardInfo.ID?
    @State private var showReorganize = false
    @State private var showUndoConfirm = false

    /// Group cards by camera model (cameraLabel) when detected, falling back
    /// to cameraType so the header always reflects the specific model.
    private var groupedCards: [(cameraType: String, cards: [CardInfo])] {
        Dictionary(grouping: appState.cards) { card in
            card.cameraLabel.isEmpty ? card.cameraType : card.cameraLabel
        }
        .sorted { $0.key < $1.key }
        .map { ($0.key, $0.value) }
    }

    private var totalClips: Int {
        appState.cards.reduce(0) { $0 + $1.clipCount }
    }

    /// Tooltip listing which folders' camera-written proxies were left out.
    private var inCameraProxyHelp: String {
        let lines = appState.skippedInCameraProxies.map {
            "\(URL(fileURLWithPath: $0.folder).lastPathComponent): \($0.count)"
        }
        return (["Only camera originals are transcoded. Skipped proxies:"] + lines)
            .joined(separator: "\n")
    }

    private var selectedCard: CardInfo? {
        guard let id = selectedCardId else { return nil }
        return appState.cards.first { $0.id == id }
    }

    var body: some View {
        Group {
            if appState.cards.isEmpty {
                emptyState
            } else {
                splitView
            }
        }
        .onAppear {
            if selectedCardId == nil {
                selectedCardId = appState.cards.first?.id
            }
            // The job name changed at execute time and the rebuilt plan still
            // needs review — re-present the reorganize sheet for resolution.
            if appState.reorgNeedsReplan {
                appState.reorgNeedsReplan = false
                showReorganize = true
            }
            if appState.requestReorganize {
                appState.requestReorganize = false
                openReorganize()
            }
        }
        .onChange(of: appState.reorgNeedsReplan) { _, needsReplan in
            if needsReplan {
                appState.reorgNeedsReplan = false
                showReorganize = true
            }
        }
        .onChange(of: appState.requestReorganize) { _, requested in
            if requested {
                appState.requestReorganize = false
                openReorganize()
            }
        }
    }

    private var splitView: some View {
        NavigationSplitView {
            sidebar
                .navigationSplitViewColumnWidth(min: 280, ideal: 340)
        } detail: {
            detail
        }
        .safeAreaInset(edge: .bottom, spacing: 0) {
            actionBar
        }
    }

    /// Shown when a scan completes but no camera media was recognized. A scan
    /// that finds nothing should guide the user, not strand them on an empty
    /// sidebar.
    private var emptyState: some View {
        ContentUnavailableView {
            Label("No camera cards found", systemImage: "questionmark.folder")
        } description: {
            Text("Nothing in this folder looked like camera media. Make sure you picked the card or offload folder, then try another.")
        } actions: {
            Button {
                appState.reset()
            } label: {
                Label("Choose Another Folder", systemImage: "folder")
            }
            .buttonStyle(.borderedProminent)
        }
    }

    private func openReorganize() {
        Task {
            await appState.detectJobName()
            await appState.buildReorgPlan()
            showReorganize = true
        }
    }

    // MARK: - Sidebar

    private var sidebar: some View {
        List(selection: $selectedCardId) {
            ForEach(groupedCards, id: \.cameraType) { group in
                Section {
                    ForEach(group.cards) { card in
                        CardSidebarRow(card: card)
                            .tag(Optional(card.id))
                    }
                } header: {
                    SectionLabel(
                        title: displayName(for: group.cameraType),
                        symbol: sectionSymbol(for: group.cameraType),
                        trailing: "\(group.cards.count)"
                    )
                }
            }
        }
        .listStyle(.sidebar)
        .safeAreaInset(edge: .bottom, spacing: 0) {
            sidebarFooter
        }
    }

    private var sidebarFooter: some View {
        HStack(alignment: .top) {
            VStack(alignment: .leading, spacing: 2) {
                Text("\(appState.selectedCardCount) of \(appState.cards.count) cards")
                    .font(.subheadline)
                    .fontWeight(.medium)
                    .monospacedDigit()
                Text("\(appState.selectedClipCount) of \(totalClips) clips selected")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .monospacedDigit()
                if appState.skippedInCameraProxyCount > 0 {
                    Text("\(appState.skippedInCameraProxyCount) in-camera proxies skipped")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .help(inCameraProxyHelp)
                }
            }
            Spacer()
            VStack(alignment: .trailing, spacing: Spacing.xs) {
                HStack(spacing: Spacing.xs) {
                    Button("All") { appState.selectAllCards() }
                        .disabled(appState.allCardsSelected)
                        .help("Include every card")
                    Button("None") { appState.deselectAllCards() }
                        .disabled(appState.selectedCardCount == 0)
                        .help("Exclude every card")
                }
                .controlSize(.small)
                .buttonStyle(.bordered)
                if appState.needsReviewCardCount > 0 {
                    Chip(
                        text: "\(appState.needsReviewCardCount) need review",
                        symbol: "questionmark.circle.fill",
                        tone: .warning
                    )
                    .help("Some cards couldn't be identified. They still transcode; label them (Label Camera…) before reorganizing footage.")
                }
            }
        }
        .padding(.horizontal, Spacing.md)
        .padding(.vertical, Spacing.sm)
        .background(.thinMaterial)
        .overlay(Divider(), alignment: .top)
    }

    // MARK: - Detail

    @ViewBuilder
    private var detail: some View {
        if let card = selectedCard {
            CardDetailView(card: card)
        } else {
            ContentUnavailableView(
                "Select a card",
                systemImage: "sidebar.left",
                description: Text("Choose a card from the sidebar to see its clips.")
            )
        }
    }

    // MARK: - Action bar

    private var actionBar: some View {
        HStack(spacing: Spacing.sm) {
            Button("Reorganize Footage") { openReorganize() }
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

            Button {
                Task { await appState.runPreflight() }
            } label: {
                Label("Continue to Preflight", systemImage: "arrow.right.circle.fill")
            }
            .buttonStyle(.borderedProminent)
            .keyboardShortcut(.defaultAction)
            .disabled(!appState.resolveConnected || appState.selectedCardCount == 0)
            .help(preflightHelp)
        }
        .padding(.horizontal, Spacing.lg)
        .padding(.vertical, Spacing.md)
        .background(.thinMaterial)
        .overlay(Divider(), alignment: .top)
        .sheet(isPresented: $showReorganize) {
            ReorganizeView()
                .environment(appState)
                .frame(minWidth: 600, minHeight: 500)
        }
    }

    private var preflightHelp: String {
        if appState.selectedCardCount == 0 { return "Select at least one card to transcode" }
        if !appState.resolveConnected { return "Connect to DaVinci Resolve first" }
        let n = appState.selectedCardCount
        return "Check \(n) card\(n == 1 ? "" : "s"), existing proxies and disk space"
    }

    private func displayName(for cameraType: String) -> String {
        cameraType.replacingOccurrences(of: "_", with: " ")
    }

    /// Cardless iPhone/iPad folders are grouped under their device family;
    /// give them the device glyph instead of the generic camera.
    private func sectionSymbol(for cameraType: String) -> String {
        let lower = cameraType.lowercased()
        if lower.hasPrefix("iphone") { return "iphone" }
        if lower.hasPrefix("ipad") { return "ipad" }
        return "camera"
    }
}

// MARK: - Sidebar Row

private struct CardSidebarRow: View {
    @Environment(AppState.self) private var appState
    let card: CardInfo

    private var isSelected: Binding<Bool> {
        Binding(
            get: { appState.isCardSelected(card) },
            set: { _ in appState.toggleCardSelection(card) }
        )
    }

    private var assignedLabel: String? {
        let label = appState.cameraAssignments[card.assignmentKey] ?? ""
        return label.isEmpty ? nil : label
    }

    var body: some View {
        HStack(spacing: Spacing.sm) {
            Toggle("Include \(card.displayLabel)", isOn: isSelected)
                .toggleStyle(.checkbox)
                .labelsHidden()
                .help(appState.isCardSelected(card) ? "Included in preflight and render" : "Excluded — click to include")

            VStack(alignment: .leading, spacing: 2) {
                HStack(spacing: Spacing.xs) {
                    Text(card.displayLabel)
                        .font(.body)
                        .fontWeight(.medium)
                        .lineLimit(1)
                    CardHealthIndicator(card: card)
                }
                HStack(spacing: 3) {
                    if assignedLabel != nil {
                        Image(systemName: "pencil")
                            .font(.caption2)
                    }
                    Text(assignedLabel ?? card.cameraLabel)
                        .lineLimit(1)
                }
                .font(.caption)
                .foregroundStyle(assignedLabel != nil ? Color.accentColor : .secondary)
            }
            .opacity(appState.isCardSelected(card) ? 1 : 0.5)

            Spacer(minLength: Spacing.xs)

            VStack(alignment: .trailing, spacing: 3) {
                Text("\(card.clipCount)")
                    .font(.caption)
                    .monospacedDigit()
                    .foregroundStyle(.secondary)
                proxyStatusChip
            }
        }
        .padding(.vertical, 2)
    }

    @ViewBuilder
    private var proxyStatusChip: some View {
        switch card.proxyStatus {
        case "complete":
            Chip(text: "Proxied", symbol: "checkmark", tone: .success)
        case "partial":
            Chip(text: "\(card.proxiedCount)/\(card.clipCount)", symbol: "arrow.clockwise",
                 tone: .warning, monospacedDigits: true)
        default:
            if card.alreadyProxied {
                Chip(text: "Proxied", symbol: "checkmark", tone: .success)
            } else if card.proxiedCount > 0 {
                Chip(text: "\(card.proxiedCount)/\(card.clipCount)", tone: .warning, monospacedDigits: true)
            } else {
                EmptyView()
            }
        }
    }
}

// MARK: - Health Indicator (confidence + collision, consolidated)

private struct CardHealthIndicator: View {
    let card: CardInfo
    @State private var showDetail = false

    private var hasIssue: Bool {
        card.collisionWarning != nil || card.hasDetectionWarning
    }

    private var symbol: String {
        if card.detection?.confidence == "conflicting" {
            return "exclamationmark.triangle.fill"
        }
        return "questionmark.circle.fill"
    }

    private var tint: Color {
        card.detection?.confidence == "conflicting" ? .red : .orange
    }

    var body: some View {
        if hasIssue {
            Button {
                showDetail = true
            } label: {
                Image(systemName: symbol)
                    .font(.caption)
                    .foregroundStyle(tint)
            }
            .buttonStyle(.plain)
            .popover(isPresented: $showDetail, arrowEdge: .trailing) {
                VStack(alignment: .leading, spacing: Spacing.sm) {
                    if let warning = card.collisionWarning {
                        Label(warning, systemImage: "exclamationmark.triangle")
                            .foregroundStyle(.orange)
                    }
                    if let detection = card.detection {
                        if detection.confidence == "conflicting" {
                            Label("Conflicting detection: \(detection.conflictReason ?? "multiple camera types")", systemImage: "exclamationmark.triangle")
                                .foregroundStyle(.red)
                        } else if detection.confidence == "inferred" {
                            Label("Detection inferred — not confirmed by sidecar or metadata", systemImage: "questionmark.circle")
                                .foregroundStyle(.orange)
                        } else if detection.confidence == "unresolved" {
                            Label("Detection unresolved", systemImage: "questionmark.circle")
                                .foregroundStyle(.orange)
                        }
                    }
                }
                .font(.callout)
                .padding(Spacing.md)
                .frame(maxWidth: 360)
            }
        }
    }
}

// MARK: - Detail Pane

private struct CardDetailView: View {
    @Environment(AppState.self) private var appState
    let card: CardInfo
    @State private var showLabelPopover = false

    private var assignedLabel: String? {
        let label = appState.cameraAssignments[card.assignmentKey] ?? ""
        return label.isEmpty ? nil : label
    }

    private var isUnidentified: Bool {
        card.cameraType == "Unknown" || card.cameraLabel == "Unidentified"
            || card.reviewReason == "unidentified-camera"
    }

    var body: some View {
        VStack(spacing: 0) {
            header
            Divider()
            Table(card.clips) {
                TableColumn("Filename") { clip in
                    Text(clip.filename)
                        .font(.system(.body, design: .monospaced))
                        .lineLimit(1)
                        .truncationMode(.middle)
                }
                TableColumn("Resolution") { clip in
                    if let r = clip.resolution { Text(r).monospacedDigit() }
                    else { Text("—").foregroundStyle(.tertiary) }
                }
                .width(min: 80, ideal: 110)
                TableColumn("FPS") { clip in
                    if let f = clip.fps { Text(fpsLabel(f)).monospacedDigit() }
                    else { Text("—").foregroundStyle(.tertiary) }
                }
                .width(min: 60, ideal: 80)
                TableColumn("Audio") { clip in
                    if let ch = clip.audioChannels, ch > 0 { Text("\(ch) ch").monospacedDigit() }
                    else { Text("—").foregroundStyle(.tertiary) }
                }
                .width(min: 60, ideal: 80)
                TableColumn("Codec") { clip in
                    if let c = clip.codec { Text(c) }
                    else { Text(clip.extension.uppercased()).foregroundStyle(.secondary) }
                }
                .width(min: 70, ideal: 100)
                TableColumn("Proxy") { clip in
                    switch clip.proxyState {
                    case "ok":
                        Image(systemName: "checkmark.circle.fill")
                            .foregroundStyle(.green)
                            .help("Has a finished proxy")
                    case "bad":
                        Image(systemName: "exclamationmark.triangle.fill")
                            .foregroundStyle(.orange)
                            .help((clip.proxyProblem ?? "Unusable proxy") + ". It will be replaced when you render.")
                    default:
                        Text("—").foregroundStyle(.tertiary)
                    }
                }
                .width(min: 44, ideal: 54)
            }
        }
    }

    private var header: some View {
        HStack(alignment: .top, spacing: Spacing.md) {
            VStack(alignment: .leading, spacing: Spacing.xs) {
                Text(card.displayLabel)
                    .font(.title2)
                    .fontWeight(.semibold)
                HStack(spacing: Spacing.xs) {
                    if let assignedLabel {
                        Text(assignedLabel)
                            .font(.subheadline)
                        Chip(text: "Labeled", symbol: "pencil", tone: .accent)
                            .help("Detected as \(card.cameraLabel). Your label is used when reorganizing and rendering.")
                    } else {
                        Text(card.cameraLabel)
                            .font(.subheadline)
                            .foregroundStyle(.secondary)
                        if isUnidentified {
                            Chip(text: "Unidentified", symbol: "questionmark.circle.fill", tone: .warning)
                                .help("No camera claimed these clips. They still transcode; label the camera to reorganize them.")
                        } else if card.needsReviewFlag {
                            Chip(text: "Needs review", symbol: "questionmark.circle.fill", tone: .warning)
                                .help(humanReason(card.reviewReason ?? ""))
                        }
                    }
                }
            }

            Spacer()

            HStack(spacing: Spacing.xs) {
                Chip(text: "\(card.clipCount) clips", tone: .neutral, monospacedDigits: true)
                proxyChip
                Button {
                    showLabelPopover = true
                } label: {
                    Label("Label Camera…", systemImage: "tag")
                }
                .controlSize(.small)
                .buttonStyle(.bordered)
                .help("Name this card's camera (or override the detected model)")
                .popover(isPresented: $showLabelPopover, arrowEdge: .bottom) {
                    CameraLabelPopover(card: card) { showLabelPopover = false }
                }
            }
        }
        .padding(Spacing.lg)
    }

    @ViewBuilder
    private var proxyChip: some View {
        switch card.proxyStatus {
        case "complete":
            Chip(text: "Fully Proxied", symbol: "checkmark.circle.fill", tone: .success)
        case "partial":
            Chip(text: "\(card.proxiedCount)/\(card.clipCount) proxied — will finish the rest",
                 symbol: "arrow.clockwise.circle.fill", tone: .warning, monospacedDigits: true)
        default:
            if card.alreadyProxied {
                Chip(text: "Proxied", symbol: "checkmark.circle.fill", tone: .success)
            } else if card.proxiedCount > 0 {
                Chip(text: "\(card.proxiedCount)/\(card.clipCount) proxied", tone: .warning, monospacedDigits: true)
            } else {
                EmptyView()
            }
        }
    }

    private func fpsLabel(_ fps: Double) -> String {
        if fps == fps.rounded() { return "\(Int(fps))" }
        return String(format: "%.2f", fps)
    }
}

// MARK: - Label Camera Popover

/// Name an unidentified card or override a detected model. Stored as a camera
/// assignment keyed by the card's source path: reorganize uses it for the
/// model folder and render applies it too.
private struct CameraLabelPopover: View {
    @Environment(AppState.self) private var appState
    let card: CardInfo
    let close: () -> Void
    @State private var text: String = ""

    private var existing: String? {
        let label = appState.cameraAssignments[card.assignmentKey] ?? ""
        return label.isEmpty ? nil : label
    }

    private var suggestions: [String] {
        var seen = Set<String>()
        var out: [String] = []
        let raw = [card.suggestedLabel ?? ""] + (card.candidates ?? []).map(\.cameraLabel)
        for label in raw {
            let trimmed = label.trimmingCharacters(in: .whitespaces)
            if !trimmed.isEmpty, trimmed != "Unidentified", seen.insert(trimmed).inserted {
                out.append(trimmed)
            }
        }
        return Array(out.prefix(4))
    }

    var body: some View {
        VStack(alignment: .leading, spacing: Spacing.md) {
            VStack(alignment: .leading, spacing: 2) {
                Text("Label Camera")
                    .font(.headline)
                Text("Detected: \(card.cameraLabel)")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }

            TextField("Camera model, e.g. FX6 or A_Cam", text: $text)
                .textFieldStyle(.roundedBorder)
                .frame(width: 260)
                .onSubmit(save)

            if !suggestions.isEmpty {
                HStack(spacing: Spacing.xs) {
                    ForEach(suggestions, id: \.self) { label in
                        Button(label) { text = label }
                            .controlSize(.small)
                            .buttonStyle(.bordered)
                    }
                }
            }

            Text("Used for the model folder when reorganizing and applied when rendering. Letters, numbers, spaces and _ . + - only.")
                .font(.caption)
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
                .frame(width: 260, alignment: .leading)

            HStack {
                if existing != nil {
                    Button("Reset", role: .destructive) {
                        appState.assignCamera(source: card.assignmentKey, label: "")
                        close()
                    }
                }
                Spacer()
                Button("Cancel", action: close)
                    .keyboardShortcut(.cancelAction)
                Button("Save", action: save)
                    .keyboardShortcut(.defaultAction)
                    .disabled(text.trimmingCharacters(in: .whitespaces).isEmpty)
            }
        }
        .padding(Spacing.lg)
        .onAppear { text = existing ?? "" }
    }

    private func save() {
        let trimmed = text.trimmingCharacters(in: .whitespaces)
        guard !trimmed.isEmpty else { return }
        appState.assignCamera(source: card.assignmentKey, label: trimmed)
        close()
    }
}
