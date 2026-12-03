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
                    StatCard(title: "Cards", value: "\(pf.totalCards)", icon: "sdcard")
                    StatCard(title: "Clips", value: "\(pf.totalClips)", icon: "film")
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

                OutputCard(outputPath: pf.outputPath)
            }
            .padding(Spacing.xl)
        }
        .safeAreaInset(edge: .bottom, spacing: 0) {
            actionBar
        }
    }

    private var actionBar: some View {
        HStack {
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

                if let summary = check?.summary ?? appState.selectedProfile?.summary {
                    Text(summary)
                        .font(.callout)
                        .foregroundStyle(.secondary)
                        .textSelection(.enabled)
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

// MARK: - Output

private struct OutputCard: View {
    @Environment(AppState.self) private var appState
    let outputPath: String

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
                    PathRow(path: outputPath)
                }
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
