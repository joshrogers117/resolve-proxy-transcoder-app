import SwiftUI
import AppKit

struct PreflightView: View {
    @Environment(AppState.self) private var appState

    private var preflight: PreflightResult? { appState.preflightResult }

    var body: some View {
        if let pf = preflight {
            content(pf: pf)
        } else {
            ContentUnavailableView("No preflight results", systemImage: "checklist")
        }
    }

    private func content(pf: PreflightResult) -> some View {
        ScrollView {
            VStack(alignment: .leading, spacing: Spacing.lg) {
                StatusBanner(pf: pf)

                LazyVGrid(
                    columns: [GridItem(.adaptive(minimum: 160), spacing: Spacing.md)],
                    spacing: Spacing.md
                ) {
                    StatCard(
                        title: "Cards",
                        value: appState.selectedCardCount == pf.totalCards
                            ? "\(pf.totalCards)"
                            : "\(appState.selectedCardCount) of \(pf.totalCards)",
                        icon: "sdcard"
                    )
                    StatCard(
                        title: "To Render",
                        value: "\(pf.clipsToRender ?? pf.totalClips) clips",
                        icon: "film"
                    )
                    StatCard(
                        title: "Estimated",
                        value: formatGB(pf.estimatedSizeGb),
                        icon: "internaldrive"
                    )
                    .overlay(alignment: .topTrailing) {
                        if appState.isCheckingProfile {
                            ProgressView()
                                .controlSize(.small)
                                .padding(Spacing.sm)
                        }
                    }
                    StatCard(
                        title: "Available",
                        value: formatGB(pf.availableSizeGb),
                        icon: "externaldrive",
                        tone: pf.availableSizeGb < pf.estimatedSizeGb ? .orange : nil
                    )
                    .overlay(alignment: .topTrailing) {
                        if appState.isRefreshingPreflight {
                            ProgressView()
                                .controlSize(.small)
                                .padding(Spacing.sm)
                        }
                    }
                }

                if !pf.cameraSummary.isEmpty {
                    CameraSummaryCard(cameraSummary: pf.cameraSummary)
                }

                // The profile's own problem is shown in the Render Settings card.
                let errors = pf.errors + [pf.spaceError].compactMap { $0 }
                if !errors.isEmpty {
                    IssuesCard(title: "Errors", symbol: "xmark.octagon", tone: .red, items: errors)
                }

                if !pf.warnings.isEmpty {
                    IssuesCard(title: "Warnings", symbol: "exclamationmark.triangle", tone: .orange, items: pf.warnings)
                }

                if let skipped = pf.skippedCards, !skipped.isEmpty {
                    SkippedCardsCard(cards: skipped)
                }

                let reviewCards = pf.cards.filter { $0.needsReviewFlag }
                if !reviewCards.isEmpty {
                    NeedsReviewNoteCard(cards: reviewCards)
                }

                RenderSettingsCard(check: pf.profileCheck)

                OutputCard(pf: pf)

                RenderOptionsCard(pf: pf)
            }
            .padding(Spacing.xl)
        }
        .safeAreaInset(edge: .bottom, spacing: 0) {
            actionBar
        }
    }

    private var actionBar: some View {
        HStack(spacing: Spacing.sm) {
            if appState.isRefreshingPreflight {
                ProgressView().controlSize(.small)
                Text("Updating…")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            } else if let error = appState.refreshError {
                Label(error, systemImage: "exclamationmark.triangle.fill")
                    .font(.caption)
                    .foregroundStyle(.orange)
                    .lineLimit(2)
            } else if let pf = preflight {
                Text(renderSummary(pf))
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
                    .monospacedDigit()
            }
            Spacer()
            Button {
                Task { await appState.startRender() }
            } label: {
                Label("Start Render", systemImage: "play.fill")
                    .frame(minWidth: 120)
            }
            .buttonStyle(.borderedProminent)
            .controlSize(.large)
            .disabled(!appState.canStartRender)
        }
        .padding(.horizontal, Spacing.lg)
        .padding(.vertical, Spacing.md)
        .background(.thinMaterial)
        .overlay(Divider(), alignment: .top)
    }

    private func renderSummary(_ pf: PreflightResult) -> String {
        let toRender = pf.clipsToRender ?? pf.totalClips
        let proxied = pf.clipsProxied ?? 0
        var text = "\(toRender) clip\(toRender == 1 ? "" : "s") to render"
        if proxied > 0 {
            text += appState.forceRerender
                ? " · \(proxied) proxied clip\(proxied == 1 ? "" : "s") will be redone"
                : " · \(proxied) already proxied"
        }
        return text
    }

    /// Format a GB value, scaling up to TB or PB when the number grows large.
    /// Uses decimal units (1 TB = 1000 GB, 1 PB = 1000 TB) to match how
    /// drives and `df` report capacity.
    private func formatGB(_ gb: Double) -> String {
        if gb >= 1000 * 1000 {
            return String(format: "%.1f PB", gb / 1_000_000)
        }
        if gb >= 1000 {
            return String(format: "%.1f TB", gb / 1000)
        }
        if gb >= 100 { return String(format: "%.0f GB", gb) }
        return String(format: "%.1f GB", gb)
    }
}

// MARK: - Status Banner

private struct StatusBanner: View {
    let pf: PreflightResult

    var body: some View {
        HStack(spacing: Spacing.md) {
            Image(systemName: pf.isReady ? "checkmark.seal.fill" : "xmark.seal.fill")
                .font(.system(size: 36))
                .foregroundStyle(pf.isReady ? .green : .red)
                .symbolRenderingMode(.hierarchical)

            VStack(alignment: .leading, spacing: 2) {
                Text(pf.isReady ? "Preflight Passed" : "Preflight Failed")
                    .font(.title2)
                    .fontWeight(.semibold)
                Text(subtitle)
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
            }

            Spacer()
        }
        .cardStyle()
    }

    private var subtitle: String {
        if pf.isReady {
            let clipsToRender = pf.clipsToRender ?? pf.totalClips
            let proxied = pf.clipsProxied ?? 0
            if clipsToRender <= 0 {
                return "Every clip already has a proxy — nothing to render"
            }
            let clipWord = clipsToRender == 1 ? "clip" : "clips"
            if proxied > 0 {
                return "Ready to render \(clipsToRender) \(clipWord) (\(proxied) already have proxies)"
            }
            return "Ready to render \(clipsToRender) \(clipWord) from \(pf.totalCards) card\(pf.totalCards == 1 ? "" : "s")"
        }
        let blocking = pf.blockingErrors
        if !blocking.isEmpty {
            return "\(blocking.count) error\(blocking.count == 1 ? "" : "s") must be resolved before rendering"
        }
        return "Fix the issues below before rendering"
    }
}

// MARK: - Camera Summary

private struct CameraSummaryCard: View {
    let cameraSummary: [String: Int]

    private var sortedCameras: [(key: String, value: Int)] {
        cameraSummary.sorted { $0.key < $1.key }
    }

    var body: some View {
        SectionCard(title: "Cameras", symbol: "camera") {
            VStack(spacing: 0) {
                ForEach(Array(sortedCameras.enumerated()), id: \.element.key) { index, camera in
                    HStack(spacing: Spacing.sm) {
                        Image(systemName: "camera.fill")
                            .font(.caption)
                            .foregroundStyle(.tertiary)
                            .frame(width: 16)
                        Text(camera.key.replacingOccurrences(of: "_", with: " "))
                            .font(.body)
                        Spacer()
                        Chip(text: "\(camera.value) clips", tone: .neutral, monospacedDigits: true)
                    }
                    .padding(.vertical, Spacing.xs)
                    if index < sortedCameras.count - 1 {
                        Divider()
                    }
                }
            }
        }
    }
}

// MARK: - Issues (Warnings / Errors)

private struct IssuesCard: View {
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

// MARK: - Skipped Cards

private struct SkippedCardsCard: View {
    let cards: [SkippedCardInfo]

    var body: some View {
        SectionCard(
            title: "Already Proxied",
            symbol: "checkmark.circle",
            tone: .green,
            trailing: "\(cards.count) card\(cards.count == 1 ? "" : "s")"
        ) {
            VStack(spacing: 0) {
                ForEach(Array(cards.enumerated()), id: \.element.id) { index, card in
                    HStack(spacing: Spacing.sm) {
                        Image(systemName: "checkmark.circle.fill")
                            .foregroundStyle(.green)
                        VStack(alignment: .leading, spacing: 2) {
                            Text("\(card.cameraLabel) · \(card.cardId)")
                                .font(.body)
                            Text(card.reason)
                                .font(.caption)
                                .foregroundStyle(.secondary)
                        }
                        Spacer()
                        Chip(text: "\(card.clipCount) clips", tone: .neutral, monospacedDigits: true)
                    }
                    .padding(.vertical, Spacing.xs)
                    if index < cards.count - 1 {
                        Divider()
                    }
                }
            }
        }
    }
}

// MARK: - Needs-Review Note (non-blocking for render)

/// Rendering proxies in place is safe regardless of camera model, so render is
/// NOT gated on needs_review. This card is an informational heads-up that some
/// cards are uncertain — the user can fix model routing via Reorganize. (Phase 5)
private struct NeedsReviewNoteCard: View {
    let cards: [CardInfo]

    var body: some View {
        SectionCard(
            title: "Uncertain Cameras",
            symbol: "questionmark.circle",
            tone: .orange,
            trailing: "\(cards.count)"
        ) {
            VStack(alignment: .leading, spacing: Spacing.sm) {
                Text("Proxies will still render correctly. To route proxies into the right model folder, assign a camera in Reorganize before rendering.")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
                ForEach(cards) { card in
                    HStack(spacing: Spacing.sm) {
                        Image(systemName: "questionmark.circle.fill")
                            .foregroundStyle(.orange)
                        VStack(alignment: .leading, spacing: 2) {
                            Text(card.cardId)
                                .font(.body)
                            Text(humanReason(card.reviewReason ?? ""))
                                .font(.caption)
                                .foregroundStyle(.secondary)
                                .lineLimit(2)
                        }
                        Spacer()
                        Chip(text: "\(card.clipCount) clips", tone: .neutral, monospacedDigits: true)
                    }
                }
            }
        }
    }
}

// MARK: - Render Settings (output profile)

private struct RenderSettingsCard: View {
    @Environment(AppState.self) private var appState
    let check: ProfileCheck?

    private var selection: Binding<String> {
        Binding(
            get: { appState.selectedProfileID },
            set: { id in Task { await appState.selectProfile(id) } }
        )
    }

    var body: some View {
        SectionCard(title: "Render Settings", symbol: "slider.horizontal.3") {
            VStack(alignment: .leading, spacing: Spacing.md) {
                HStack(spacing: Spacing.sm) {
                    Picker("Output profile", selection: selection) {
                        Section("Built-in") {
                            ForEach(appState.builtinProfiles) { profile in
                                Text(profile.name).tag(profile.id)
                            }
                        }
                        if !appState.userProfiles.isEmpty {
                            Section("Your Profiles") {
                                ForEach(appState.userProfiles) { profile in
                                    Text(profile.name).tag(profile.id)
                                }
                            }
                        }
                    }
                    .labelsHidden()
                    .frame(maxWidth: 320)
                    .disabled(appState.outputProfiles.isEmpty)

                    Button("Edit Profiles…") {
                        appState.showProfilesEditor = true
                    }
                    .buttonStyle(.bordered)

                    Spacer()
                }

                if let profile = appState.selectedProfile {
                    SpecStrip(profile: profile)
                        .help(check?.summary ?? profile.summary ?? "")
                }

                statusRow
            }
        }
    }

    @ViewBuilder
    private var statusRow: some View {
        if appState.isCheckingProfile {
            HStack(spacing: Spacing.xs) {
                ProgressView().controlSize(.small)
                Text("Checking with Resolve…")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
        } else if let check {
            switch check.status {
            case "ok":
                Label("Resolve can render this.", systemImage: "checkmark.circle.fill")
                    .font(.caption)
                    .foregroundStyle(.green)
            case "error":
                Label(check.message ?? "Resolve can't render this profile.",
                      systemImage: "xmark.octagon.fill")
                    .font(.caption)
                    .foregroundStyle(.red)
                    .fixedSize(horizontal: false, vertical: true)
            default:
                Label(check.message ?? "Not confirmed with Resolve yet.",
                      systemImage: "exclamationmark.triangle.fill")
                    .font(.caption)
                    .foregroundStyle(.orange)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
    }
}

// MARK: - Spec Summary Strip

/// The proxy spec at a glance: container, codec, raster, audio and naming.
private struct SpecStrip: View {
    let profile: OutputProfile

    var body: some View {
        ViewThatFits(in: .horizontal) {
            HStack(spacing: Spacing.xs) { pills }
            VStack(alignment: .leading, spacing: Spacing.xs) {
                HStack(spacing: Spacing.xs) { firstRow }
                HStack(spacing: Spacing.xs) { secondRow }
            }
        }
    }

    @ViewBuilder private var pills: some View {
        firstRow
        secondRow
    }

    @ViewBuilder private var firstRow: some View {
        Chip(text: "\(profile.containerLabel) \(profile.outputExtension)", symbol: "shippingbox")
            .help("Container")
        Chip(text: [profile.displayCodec, profile.bitrateLabel, profile.encodingProfile.isEmpty ? nil : profile.encodingProfile]
                .compactMap { $0 }.joined(separator: " · "),
             symbol: "film")
            .help("Codec")
        Chip(text: profile.rasterLabel, symbol: "aspectratio")
            .help("Frame size (aspect ratio always kept)")
    }

    @ViewBuilder private var secondRow: some View {
        Chip(text: profile.audioLabel,
             symbol: profile.exportsAudio ? "waveform" : "speaker.slash")
            .help("Audio")
        if profile.renamesOutput {
            Chip(text: profile.namingExample(), symbol: "textformat", tone: .accent)
                .help("Proxy file names (Premiere relinks by name; keep the prefix/suffix in mind when attaching)")
        }
    }
}

// MARK: - Output

private struct OutputCard: View {
    @Environment(AppState.self) private var appState
    let pf: PreflightResult
    @State private var showFolders = false

    /// Selected cards grouped by their proxy folder.
    private var destinations: [(folder: String, cards: [CardInfo])] {
        let selected = pf.cards.filter { appState.isCardSelected($0) }
        let grouped = Dictionary(grouping: selected) { $0.proxyFolder ?? "" }
        return grouped
            .map { (folder: $0.key, cards: $0.value.sorted { $0.cardId < $1.cardId }) }
            .sorted { $0.folder < $1.folder }
    }

    var body: some View {
        SectionCard(title: "Output", symbol: "folder") {
            VStack(alignment: .leading, spacing: Spacing.md) {
                Picker("Proxy destination", selection: Bindable(appState).outputMode) {
                    Text("Next to source").tag("sibling")
                    Text("Custom folder").tag("custom_root")
                }
                .pickerStyle(.segmented)
                .labelsHidden()

                if appState.outputMode == "custom_root" {
                    CustomOutputRow()
                } else {
                    Text("Each camera folder gets a sibling “_Proxy” folder.")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }

                if !destinations.isEmpty {
                    DisclosureGroup(isExpanded: $showFolders) {
                        VStack(alignment: .leading, spacing: Spacing.sm) {
                            ForEach(destinations, id: \.folder) { dest in
                                VStack(alignment: .leading, spacing: 2) {
                                    if dest.folder.isEmpty {
                                        Text("Decided at render start")
                                            .font(.callout)
                                            .foregroundStyle(.secondary)
                                    } else {
                                        PathRow(path: dest.folder)
                                    }
                                    Text(dest.cards.map(\.displayLabel).joined(separator: ", "))
                                        .font(.caption)
                                        .foregroundStyle(.secondary)
                                        .lineLimit(2)
                                        .padding(.leading, Spacing.sm)
                                }
                            }
                        }
                        .padding(.top, Spacing.xs)
                    } label: {
                        Text("Where proxies will go · \(destinations.count) folder\(destinations.count == 1 ? "" : "s")")
                            .font(.callout)
                    }
                }
            }
        }
    }
}

// MARK: - Render Options

private struct RenderOptionsCard: View {
    @Environment(AppState.self) private var appState
    let pf: PreflightResult

    private var hasProxied: Bool {
        (pf.clipsProxied ?? 0) > 0 || !(pf.skippedCards ?? []).isEmpty || appState.forceRerender
    }

    var body: some View {
        @Bindable var state = appState
        SectionCard(title: "Render Options", symbol: "gearshape") {
            VStack(alignment: .leading, spacing: Spacing.md) {
                if hasProxied {
                    VStack(alignment: .leading, spacing: 2) {
                        Toggle("Re-render already proxied clips", isOn: $state.forceRerender)
                            .toggleStyle(.checkbox)
                        Text(appState.forceRerender
                             ? "Every selected clip renders again. Existing proxies are only replaced once the new file verifies."
                             : "Off: clips with a finished proxy are skipped and only the rest render.")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                            .padding(.leading, 20)
                    }
                }

                LabeledContent("Resolve project") {
                    Picker("Resolve project", selection: $state.resolveProjectMode) {
                        Text("New project per run").tag("new")
                        Text("Reuse “Proxy Transcoder” project").tag("reuse")
                    }
                    .labelsHidden()
                    .fixedSize()
                }
                .font(.callout)
            }
        }
    }
}

private struct PathRow: View {
    let path: String

    var body: some View {
        HStack(spacing: Spacing.sm) {
            Image(systemName: "folder.fill")
                .foregroundStyle(.secondary)
            Text(path)
                .font(.system(.callout, design: .monospaced))
                .lineLimit(1)
                .truncationMode(.middle)
                .textSelection(.enabled)
            Spacer()
        }
        .padding(Spacing.sm)
        .background(.quaternary.opacity(0.5), in: RoundedRectangle(cornerRadius: Radius.sm))
    }
}

private struct CustomOutputRow: View {
    @Environment(AppState.self) private var appState

    var body: some View {
        VStack(alignment: .leading, spacing: Spacing.sm) {
            HStack(spacing: Spacing.sm) {
                Image(systemName: "folder.fill")
                    .foregroundStyle(appState.customOutputPath != nil ? .secondary : .tertiary)
                Text(appState.customOutputPath ?? "No folder selected")
                    .font(.system(.callout, design: .monospaced))
                    .foregroundStyle(appState.customOutputPath != nil ? .primary : .secondary)
                    .lineLimit(1)
                    .truncationMode(.middle)
                    .textSelection(.enabled)
                Spacer()
                Button("Choose…") {
                    let panel = NSOpenPanel()
                    panel.canChooseFiles = false
                    panel.canChooseDirectories = true
                    panel.allowsMultipleSelection = false
                    panel.prompt = "Select Proxy Output Folder"
                    if panel.runModal() == .OK, let url = panel.url {
                        appState.customOutputPath = url.path
                    }
                }
                .buttonStyle(.bordered)
            }
            .padding(Spacing.sm)
            .background(.quaternary.opacity(0.5), in: RoundedRectangle(cornerRadius: Radius.sm))

            if let error = appState.customOutputError {
                Label(error, systemImage: "exclamationmark.triangle.fill")
                    .font(.caption)
                    .foregroundStyle(.red)
            }
        }
    }
}
