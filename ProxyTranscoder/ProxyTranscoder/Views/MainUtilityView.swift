import SwiftUI
import AppKit
import UniformTypeIdentifiers

/// The whole app in one compact window: drop a folder, check the cards, the
/// output preset and the destination, press Start. Preflight runs on its own
/// in the background, so there are no steps to click through.
struct MainUtilityView: View {
    @Environment(AppState.self) private var appState

    var body: some View {
        switch appState.step {
        case .ready:
            ReadyView()
        default:
            IdleView()
        }
    }
}

// MARK: - Folder drop

private struct FolderDropModifier: ViewModifier {
    @Environment(AppState.self) private var appState
    @Binding var isTargeted: Bool

    func body(content: Content) -> some View {
        content.onDrop(of: [UTType.fileURL], isTargeted: $isTargeted) { providers in
            guard appState.canChangeFolder, let provider = providers.first else { return false }
            _ = provider.loadObject(ofClass: URL.self) { url, _ in
                guard let url else { return }
                var isDir: ObjCBool = false
                guard FileManager.default.fileExists(atPath: url.path, isDirectory: &isDir),
                      isDir.boolValue else { return }
                Task { @MainActor in await appState.scan(folder: url) }
            }
            return true
        }
    }
}

extension View {
    /// Dropping a folder here scans it immediately.
    func acceptsFolderDrop(isTargeted: Binding<Bool>) -> some View {
        modifier(FolderDropModifier(isTargeted: isTargeted))
    }
}

// MARK: - Idle

private struct IdleView: View {
    @Environment(AppState.self) private var appState
    @State private var isDragOver = false

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: Spacing.lg) {
                header
                DropZone(isDragOver: isDragOver) { appState.chooseFolderAndScan() }
                    .frame(height: 210)
                if !appState.recentFolders.isEmpty {
                    RecentFoldersSection()
                }
            }
            .padding(.horizontal, Spacing.lg + 4)
            .padding(.top, Spacing.lg)
            .padding(.bottom, Spacing.xl)
        }
        .scrollBounceBehavior(.basedOnSize)
        .acceptsFolderDrop(isTargeted: $isDragOver)
        .safeAreaInset(edge: .bottom, spacing: 0) {
            ActiveProfileBar()
        }
    }

    private var header: some View {
        HStack(alignment: .center, spacing: Spacing.md) {
            Image(systemName: "film.stack")
                .font(.system(size: 30, weight: .regular))
                .foregroundStyle(.tint)
                .symbolRenderingMode(.hierarchical)
                .frame(width: 44, height: 44)
                .background(Color.accentColor.opacity(0.12), in: RoundedRectangle(cornerRadius: Radius.md, style: .continuous))
            VStack(alignment: .leading, spacing: 2) {
                Text("Proxy Transcoder")
                    .font(.system(.title2, design: .rounded))
                    .fontWeight(.semibold)
                Text("Drop a shoot folder or camera card to transcode proxies in Resolve.")
                    .font(.callout)
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
    }
}

private struct DropZone: View {
    let isDragOver: Bool
    let choose: () -> Void
    @State private var isHovering = false

    var body: some View {
        Button(action: choose) {
            ZStack {
                RoundedRectangle(cornerRadius: Radius.lg, style: .continuous)
                    .fill(isDragOver
                          ? Color.accentColor.opacity(0.10)
                          : Color.primary.opacity(isHovering ? 0.045 : 0.025))
                RoundedRectangle(cornerRadius: Radius.lg, style: .continuous)
                    .strokeBorder(
                        isDragOver ? Color.accentColor : Color.secondary.opacity(0.45),
                        style: StrokeStyle(lineWidth: isDragOver ? 2 : 1.25, dash: [7, 5])
                    )
                VStack(spacing: Spacing.sm) {
                    Image(systemName: isDragOver ? "arrow.down.circle.fill" : "arrow.down.to.line.circle")
                        .font(.system(size: 38, weight: .light))
                        .foregroundStyle(isDragOver ? Color.accentColor : Color.secondary)
                        .symbolRenderingMode(.hierarchical)
                    Text(isDragOver ? "Release to scan" : "Drop a folder here")
                        .font(.headline)
                    Text("Shoot folder, DIT offload or a single camera card")
                        .font(.callout)
                        .foregroundStyle(.secondary)
                    Text("Choose Folder…")
                        .font(.callout.weight(.medium))
                        .padding(.horizontal, Spacing.md)
                        .padding(.vertical, 5)
                        .background(.background, in: Capsule())
                        .overlay(Capsule().strokeBorder(Color.secondary.opacity(0.35), lineWidth: 0.5))
                        .shadow(color: .black.opacity(0.06), radius: 1, y: 1)
                        .padding(.top, Spacing.xs)
                }
                .padding(.horizontal, Spacing.lg)
            .padding(.top, Spacing.md)
            .padding(.bottom, Spacing.xl)
            }
            .contentShape(RoundedRectangle(cornerRadius: Radius.lg, style: .continuous))
        }
        .buttonStyle(.plain)
        .onHover { isHovering = $0 }
        .animation(.easeOut(duration: 0.15), value: isDragOver)
        .animation(.easeOut(duration: 0.15), value: isHovering)
        .help("Choose a folder to scan (⌘O)")
    }
}

private struct RecentFoldersSection: View {
    @Environment(AppState.self) private var appState

    var body: some View {
        VStack(alignment: .leading, spacing: Spacing.sm) {
            Text("Recent")
                .font(.subheadline.weight(.semibold))
                .foregroundStyle(.secondary)
                .padding(.leading, Spacing.xs)
            VStack(spacing: 0) {
                ForEach(Array(appState.recentFolders.enumerated()), id: \.element) { index, path in
                    RecentFolderRow(path: path)
                    if index < appState.recentFolders.count - 1 {
                        Divider().padding(.leading, 40)
                    }
                }
            }
            .padding(.vertical, 2)
            .background(.background.opacity(0.6), in: RoundedRectangle(cornerRadius: Radius.md, style: .continuous))
            .overlay(
                RoundedRectangle(cornerRadius: Radius.md, style: .continuous)
                    .strokeBorder(Color(nsColor: .separatorColor), lineWidth: 0.5)
            )
        }
    }
}

private struct RecentFolderRow: View {
    @Environment(AppState.self) private var appState
    let path: String
    @State private var isHovering = false

    /// Cached by AppState (checked off the main thread), never read from
    /// disk while drawing.
    private var isAvailable: Bool {
        appState.isRecentFolderAvailable(path)
    }

    private var isExternal: Bool { path.hasPrefix("/Volumes/") }

    private var name: String { URL(fileURLWithPath: path).lastPathComponent }

    private var parent: String {
        Format.path(URL(fileURLWithPath: path).deletingLastPathComponent().path)
    }

    var body: some View {
        Button {
            Task { await appState.scan(folder: URL(fileURLWithPath: path)) }
        } label: {
            HStack(spacing: Spacing.sm + 2) {
                Image(systemName: isAvailable ? (isExternal ? "externaldrive.fill" : "folder.fill")
                                              : "externaldrive.badge.xmark")
                    .font(.body)
                    .foregroundStyle(isAvailable ? Color.accentColor : Color.secondary)
                    .frame(width: 22)
                VStack(alignment: .leading, spacing: 1) {
                    Text(name)
                        .font(.body.weight(.medium))
                        .foregroundStyle(isAvailable ? .primary : .secondary)
                        .lineLimit(1)
                    Text(isAvailable ? parent : "Not connected · \(parent)")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                        .truncationMode(.middle)
                }
                Spacer(minLength: Spacing.sm)
                if isAvailable {
                    Image(systemName: "chevron.right")
                        .font(.caption.weight(.semibold))
                        .foregroundStyle(.tertiary)
                        .opacity(isHovering ? 1 : 0.5)
                }
            }
            .padding(.horizontal, Spacing.md)
            .padding(.vertical, 7)
            .background(isHovering && isAvailable ? Color.primary.opacity(0.05) : .clear)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .disabled(!isAvailable)
        .onHover { isHovering = $0 }
        .help(isAvailable ? "Scan \(path)" : "\(path) isn't available. Connect the drive to scan it.")
        .contextMenu {
            Button("Show in Finder") {
                NSWorkspace.shared.selectFile(path, inFileViewerRootedAtPath: "")
            }
            .disabled(!isAvailable)
            Button("Remove from Recents") { appState.removeRecentFolder(path) }
        }
    }
}

/// The current output preset, visible (and changeable) before any folder.
private struct ActiveProfileBar: View {
    @Environment(AppState.self) private var appState

    var body: some View {
        HStack(spacing: Spacing.md) {
            VStack(alignment: .leading, spacing: 3) {
                ProfilePicker()
                    .fixedSize()
                if let profile = appState.selectedProfile {
                    Text(profile.compactSummary)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                        .truncationMode(.tail)
                        .help(profile.summary ?? profile.compactSummary)
                }
            }
            Spacer(minLength: Spacing.sm)
            Button("Customize…") { appState.showProfilesEditor = true }
                .disabled(!appState.canOpenProfilesEditor)
        }
        .padding(.horizontal, Spacing.lg)
        .padding(.vertical, Spacing.md)
        .background(.bar)
        .overlay(Divider(), alignment: .top)
    }
}

// MARK: - Ready

private struct ReadyView: View {
    @Environment(AppState.self) private var appState
    @State private var isDragOver = false

    var body: some View {
        GeometryReader { geo in
            ScrollView {
                VStack(alignment: .leading, spacing: Spacing.md) {
                    // The card list takes the extra height when the window
                    // is made taller (the other sections need ~480 pt).
                    SourceCardsSection(maxListHeight: geo.size.height - 480)
                    OutputSection()
                    DestinationSection()
                    IssuesSection()
                }
                .padding(.horizontal, Spacing.lg)
                .padding(.top, Spacing.md)
                .padding(.bottom, Spacing.xl)
            }
            .scrollBounceBehavior(.basedOnSize)
        }
        .acceptsFolderDrop(isTargeted: $isDragOver)
        .overlay {
            if isDragOver {
                FolderDropHighlight(title: "Drop to scan this folder instead")
            }
        }
        .safeAreaInset(edge: .bottom, spacing: 0) {
            StartBar()
        }
    }
}

// MARK: - Pinned Start bar

private struct StartBar: View {
    @Environment(AppState.self) private var appState

    private var pf: PreflightResult? { appState.preflightResult }

    private var toRender: Int? { pf?.clipsToRender }

    private var primaryText: String {
        if appState.selectedCardCount == 0 { return "Select at least one card" }
        guard let toRender else { return "\(Format.plural(appState.selectedClipCount, "clip")) selected" }
        if toRender == 0 { return "All clips already proxied" }
        return "\(Format.plural(toRender, "clip")) to render"
    }

    private var secondaryText: String? {
        guard let pf, appState.selectedCardCount > 0 else { return nil }
        var parts: [String] = []
        if (toRender ?? 0) > 0 { parts.append("~\(Format.gb(pf.estimatedSizeGb)) needed") }
        if pf.availableSizeGb > 0 { parts.append("\(Format.gb(pf.availableSizeGb)) free") }
        if let proxied = pf.clipsProxied, proxied > 0, !appState.forceRerender {
            parts.append("\(proxied) already proxied")
        }
        return parts.isEmpty ? nil : parts.joined(separator: " · ")
    }

    /// A short orange hint when Start is blocked for a reason the user can fix.
    private var blockedHint: String? {
        guard let reason = appState.startBlockedReason, reason != "Checking destination…",
              reason != "Reading clips in Resolve…",
              appState.selectedCardCount > 0, toRender != 0 else { return nil }
        return reason
    }

    /// Resolve's clip read holds the bridge; destination checks wait for it.
    private var waitingOnResolve: Bool {
        appState.isSyncingResolve && appState.isRefreshingPreflight
    }

    private var buttonTitle: String {
        if let toRender, toRender > 0 { return "Render \(Format.plural(toRender, "Clip"))" }
        return "Start Render"
    }

    var body: some View {
        HStack(spacing: Spacing.md) {
            VStack(alignment: .leading, spacing: 2) {
                Text(primaryText)
                    .font(.headline)
                    .monospacedDigit()
                HStack(spacing: 5) {
                    if appState.isRefreshingPreflight || appState.isCheckingProfile {
                        ProgressView().controlSize(.mini)
                    }
                    if let refreshError = appState.refreshError, !appState.isRefreshingPreflight {
                        Label(refreshError, systemImage: "exclamationmark.triangle.fill")
                            .foregroundStyle(.red)
                            .lineLimit(1)
                            .truncationMode(.tail)
                            .help(refreshError)
                        Button("Retry") {
                            Task { await appState.refreshPreflightForDestination() }
                        }
                        .buttonStyle(.link)
                    } else if waitingOnResolve {
                        Text("Reading clips in Resolve…")
                            .foregroundStyle(.secondary)
                    } else if let blockedHint {
                        Label(blockedHint, systemImage: "exclamationmark.circle.fill")
                            .foregroundStyle(.orange)
                            .lineLimit(1)
                            .truncationMode(.tail)
                    } else if let secondaryText {
                        Text(secondaryText)
                            .foregroundStyle(.secondary)
                    } else if appState.isRefreshingPreflight {
                        Text("Checking destination…")
                            .foregroundStyle(.secondary)
                    }
                }
                .font(.caption)
                .monospacedDigit()
                .help(appState.startBlockedReason ?? "")
                if appState.attentionCardCount > 0 {
                    Label("\(Format.plural(appState.attentionCardCount, "card")) need\(appState.attentionCardCount == 1 ? "s" : "") a look",
                          systemImage: "exclamationmark.triangle.fill")
                        .font(.caption)
                        .foregroundStyle(.orange)
                        .help("Flagged cards (no confident camera label, or a collision) are listed first. They still render; label them before organizing.")
                }
            }
            Spacer(minLength: Spacing.sm)
            Button {
                Task { await appState.startRender() }
            } label: {
                Label(buttonTitle, systemImage: "play.fill")
                    .padding(.horizontal, Spacing.sm)
            }
            .buttonStyle(.borderedProminent)
            .controlSize(.large)
            .keyboardShortcut(.defaultAction)
            .disabled(!appState.canStartRender)
            .help(appState.startBlockedReason ?? "Render proxies in DaVinci Resolve")
        }
        .padding(.horizontal, Spacing.lg)
        .padding(.vertical, Spacing.md)
        .background(Color(nsColor: .windowBackgroundColor))
        .overlay(Divider(), alignment: .top)
    }
}

// MARK: - Shared profile picker

struct ProfilePicker: View {
    @Environment(AppState.self) private var appState

    private var selection: Binding<String> {
        Binding(
            get: { appState.selectedProfileID },
            set: { id in Task { await appState.selectProfile(id) } }
        )
    }

    var body: some View {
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
            if appState.outputProfiles.isEmpty {
                Text("Loading…").tag(appState.selectedProfileID)
            }
        }
        .labelsHidden()
        .disabled(appState.outputProfiles.isEmpty || appState.step == .rendering)
    }
}

extension OutputProfile {
    /// One line: "QuickTime · ProRes 422 Proxy · Fit 1080p · PCM 24-bit 48 kHz · <clip>_Proxy.mov"
    var compactSummary: String {
        let codec = displayCodec.hasPrefix("Apple ") ? String(displayCodec.dropFirst(6)) : displayCodec
        var parts = [containerLabel, codec]
        if let bitrateLabel, bitrateMode == "fixed" { parts.append(bitrateLabel) }
        parts.append(rasterLabel)
        parts.append(exportsAudio ? audioLabel.replacingOccurrences(of: " · Source channels", with: "") : "No audio")
        if let lutLabel { parts.append(lutLabel) }
        if renamesOutput { parts.append(namingExample(sampleStem: "<clip>")) }
        return parts.joined(separator: " · ")
    }
}
