import SwiftUI
import AppKit

/// Section title used inside the grouped boxes.
private struct BoxTitle: View {
    let title: String
    let symbol: String

    var body: some View {
        Label {
            Text(title).font(.headline)
        } icon: {
            Image(systemName: symbol).foregroundStyle(.secondary)
        }
    }
}

// MARK: - Output

/// The output preset: pick a profile, see exactly what it writes, and
/// whether this Resolve can render it.
struct OutputSection: View {
    @Environment(AppState.self) private var appState

    var body: some View {
        VStack(alignment: .leading, spacing: Spacing.sm + 2) {
            HStack(spacing: Spacing.sm) {
                BoxTitle(title: "Output", symbol: "film")
                Spacer(minLength: Spacing.sm)
                ProfilePicker()
                    .frame(maxWidth: 240)
                Button("Customize…") { appState.showProfilesEditor = true }
                    .help("Edit codec, size, audio and naming (⌘,)")
                    .disabled(!appState.canOpenProfilesEditor)
            }

            if let profile = appState.selectedProfile {
                SpecPills(profile: profile)
            }

            CodecStatusLine()
        }
        .padding(Spacing.md)
        .groupBox()
    }
}

/// The spec at a glance: container + codec, raster, audio, naming.
struct SpecPills: View {
    let profile: OutputProfile

    private var codecText: String {
        var parts = [profile.containerLabel, profile.displayCodec]
        if let bitrate = profile.bitrateLabel { parts.append(bitrate) }
        if !profile.encodingProfile.isEmpty { parts.append(profile.encodingProfile) }
        return parts.joined(separator: " · ")
    }

    var body: some View {
        FlowLayout(spacing: 6, lineSpacing: 6) {
            Chip(text: codecText, symbol: "shippingbox")
                .help("Container and codec")
            Chip(text: profile.rasterLabel, symbol: "aspectratio")
                .help(profile.padsToFrame
                      ? "Frame size (scaled to fit, then letterboxed/pillarboxed to the exact frame)"
                      : "Frame size (aspect ratio is always kept; never upscaled)")
            Chip(text: profile.audioLabel, symbol: profile.exportsAudio ? "waveform" : "speaker.slash")
                .help("Audio")
            if let lut = profile.lutLabel {
                Chip(text: lut, symbol: "camera.filters", tone: .accent)
                    .help(profile.lutMode == "custom" ? profile.lutPath : "Each clip's matching camera .cube LUT is applied when present")
            }
            if profile.renamesOutput {
                Chip(text: profile.namingExample(sampleStem: "<clip>"), symbol: "textformat", tone: .accent)
                    .help("Proxy file names. Premiere relinks by name, so keep the prefix/suffix in mind when attaching.")
            }
        }
    }
}

private struct CodecStatusLine: View {
    @Environment(AppState.self) private var appState

    var body: some View {
        Group {
            if appState.isCheckingProfile {
                HStack(spacing: 5) {
                    ProgressView().controlSize(.mini)
                    Text("Checking with Resolve…").foregroundStyle(.secondary)
                }
            } else if let check = appState.preflightResult?.profileCheck {
                switch check.status {
                case "ok" where appState.resolveConnected:
                    Label("Ready in Resolve", systemImage: "checkmark.circle.fill")
                        .foregroundStyle(.green)
                case "error":
                    Label(check.message ?? "Resolve can't render this profile.", systemImage: "xmark.octagon.fill")
                        .foregroundStyle(.red)
                        .fixedSize(horizontal: false, vertical: true)
                default:
                    if check.status == "ok" || !appState.resolveConnected {
                        Label("Open Resolve to verify the codec", systemImage: "exclamationmark.triangle.fill")
                            .foregroundStyle(.orange)
                    } else if appState.isSyncingResolve {
                        HStack(spacing: 5) {
                            ProgressView().controlSize(.mini)
                            Text("Verifying codec with Resolve…").foregroundStyle(.secondary)
                        }
                    } else {
                        Label(check.message ?? "Checked again when the render starts.",
                              systemImage: "exclamationmark.triangle.fill")
                            .foregroundStyle(.orange)
                            .lineLimit(2)
                    }
                }
            } else if !appState.resolveConnected {
                Label("Open Resolve to verify the codec", systemImage: "exclamationmark.triangle.fill")
                    .foregroundStyle(.orange)
            } else {
                Label("Verified when a folder is loaded", systemImage: "circle.dashed")
                    .foregroundStyle(.secondary)
            }
        }
        .font(.caption)
    }
}

// MARK: - Destination

struct DestinationSection: View {
    @Environment(AppState.self) private var appState
    @State private var showFolders = false

    /// Selected cards grouped by the proxy folder they render into.
    private var destinations: [(folder: String, cards: [CardInfo])] {
        let selected = appState.cards.filter { appState.isCardSelected($0) }
        let grouped = Dictionary(grouping: selected) { $0.proxyFolder ?? "" }
        return grouped
            .map { (folder: $0.key, cards: $0.value.sorted { $0.cardId < $1.cardId }) }
            .sorted { $0.folder < $1.folder }
    }

    private var showRerenderToggle: Bool {
        (appState.preflightResult?.clipsProxied ?? 0) > 0
            || !(appState.preflightResult?.skippedCards ?? []).isEmpty
            || appState.forceRerender
    }

    var body: some View {
        @Bindable var state = appState
        VStack(alignment: .leading, spacing: Spacing.sm + 2) {
            HStack(spacing: Spacing.sm) {
                BoxTitle(title: "Destination", symbol: "externaldrive")
                Spacer(minLength: Spacing.sm)
                Picker("Proxy destination", selection: $state.outputMode) {
                    Text("Beside Originals").tag("sibling")
                    Text("Custom Folder").tag("custom_root")
                }
                .pickerStyle(.segmented)
                .labelsHidden()
                .fixedSize()
            }

            if appState.outputMode == "custom_root" {
                customFolderRow
            } else {
                Text("Each camera folder gets a “_Proxy” folder next to it.")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }

            if !destinations.isEmpty, !(destinations.count == 1 && destinations[0].folder.isEmpty) {
                DisclosureGroup(isExpanded: $showFolders) {
                    VStack(alignment: .leading, spacing: 6) {
                        ForEach(destinations, id: \.folder) { dest in
                            destinationRow(dest)
                        }
                    }
                    .padding(.top, Spacing.xs)
                } label: {
                    Text("Where proxies will go (\(Format.plural(destinations.count, "folder")))")
                        .font(.callout)
                        .contentShape(Rectangle())
                        .onTapGesture { withAnimation(.easeOut(duration: 0.15)) { showFolders.toggle() } }
                }
            }

            Divider().padding(.vertical, 2)

            HStack(spacing: Spacing.md) {
                if showRerenderToggle {
                    Toggle("Re-render proxied clips", isOn: $state.forceRerender)
                        .toggleStyle(.checkbox)
                        .help(appState.forceRerender
                              ? "Every selected clip renders again. Old proxies are replaced only after the new file verifies."
                              : "Off: clips with a finished proxy are skipped.")
                }
                Spacer(minLength: Spacing.sm)
                Text("Resolve project")
                    .foregroundStyle(.secondary)
                Picker("Resolve project", selection: $state.resolveProjectMode) {
                    Text("Reuse “Proxy Transcoder”").tag("reuse")
                    Text("New project per run").tag("new")
                }
                .labelsHidden()
                .fixedSize()
            }
            .font(.callout)
            .controlSize(.small)
        }
        .padding(Spacing.md)
        .groupBox()
    }

    private var customFolderRow: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: Spacing.sm) {
                Image(systemName: "folder.fill")
                    .foregroundStyle(appState.customOutputPath != nil ? Color.accentColor : Color.secondary)
                Text(appState.customOutputPath.map(Format.path) ?? "No folder chosen")
                    .font(.callout)
                    .foregroundStyle(appState.customOutputPath != nil ? .primary : .secondary)
                    .lineLimit(1)
                    .truncationMode(.middle)
                    .textSelection(.enabled)
                Spacer(minLength: Spacing.sm)
                Button(appState.customOutputPath == nil ? "Choose…" : "Change…") {
                    appState.chooseCustomOutputFolder()
                }
                .controlSize(.small)
            }
            .padding(.horizontal, Spacing.sm)
            .padding(.vertical, 6)
            .background(Color.primary.opacity(0.04), in: RoundedRectangle(cornerRadius: Radius.sm, style: .continuous))

            if let error = appState.customOutputError {
                Label(error, systemImage: "exclamationmark.triangle.fill")
                    .font(.caption)
                    .foregroundStyle(.red)
            } else {
                Text("Proxies go into “{Camera}_Proxy” folders here, e.g. on LucidLink.")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
        }
    }

    private func destinationRow(_ dest: (folder: String, cards: [CardInfo])) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: Spacing.sm) {
            Image(systemName: "folder")
                .font(.caption)
                .foregroundStyle(.secondary)
            VStack(alignment: .leading, spacing: 1) {
                if dest.folder.isEmpty {
                    Text("Decided at render start")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                } else {
                    Button {
                        revealNearestExisting(dest.folder)
                    } label: {
                        Text(Format.path(dest.folder))
                            .font(.caption)
                            .lineLimit(1)
                            .truncationMode(.head)
                    }
                    .buttonStyle(.plain)
                    .help(dest.folder)
                }
                Text(dest.cards.map(\.displayLabel).joined(separator: ", "))
                    .font(.caption2)
                    .foregroundStyle(.tertiary)
                    .lineLimit(1)
            }
        }
    }

    /// Reveal the proxy folder, or the nearest parent that exists yet.
    private func revealNearestExisting(_ path: String) {
        var url = URL(fileURLWithPath: path)
        while !FileManager.default.fileExists(atPath: url.path), url.pathComponents.count > 1 {
            url.deleteLastPathComponent()
        }
        NSWorkspace.shared.selectFile(nil, inFileViewerRootedAtPath: url.path)
    }
}

// MARK: - Issues

/// Only shown when something needs attention.
struct IssuesSection: View {
    @Environment(AppState.self) private var appState
    @State private var showWarnings = false

    /// Blocking problems (the codec error is shown with the output preset).
    private var errors: [String] {
        guard let pf = appState.preflightResult else { return [] }
        return pf.errors + [pf.spaceError].compactMap { $0 }
    }

    private var warnings: [String] {
        var items = appState.preflightResult?.warnings ?? []
        if let error = appState.resolveSyncError { items.insert(error, at: 0) }
        items.append(contentsOf: appState.profileLoadWarnings)
        return items
    }

    var body: some View {
        if !errors.isEmpty || !warnings.isEmpty {
            VStack(alignment: .leading, spacing: Spacing.sm) {
                if !errors.isEmpty {
                    VStack(alignment: .leading, spacing: 4) {
                        ForEach(errors, id: \.self) { error in
                            Label(error, systemImage: "xmark.octagon.fill")
                                .font(.callout)
                                .foregroundStyle(.red)
                                .fixedSize(horizontal: false, vertical: true)
                                .textSelection(.enabled)
                        }
                    }
                    .padding(Spacing.md)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(Color.red.opacity(0.10), in: RoundedRectangle(cornerRadius: Radius.md, style: .continuous))
                    .overlay(RoundedRectangle(cornerRadius: Radius.md, style: .continuous)
                        .strokeBorder(Color.red.opacity(0.3), lineWidth: 0.5))
                }

                if !warnings.isEmpty {
                    DisclosureGroup(isExpanded: $showWarnings) {
                        VStack(alignment: .leading, spacing: 6) {
                            ForEach(warnings, id: \.self) { warning in
                                HStack(alignment: .firstTextBaseline, spacing: 6) {
                                    Circle().fill(Color.orange).frame(width: 4, height: 4)
                                        .alignmentGuide(.firstTextBaseline) { $0[.bottom] + 1 }
                                    Text(warning)
                                        .font(.caption)
                                        .fixedSize(horizontal: false, vertical: true)
                                        .textSelection(.enabled)
                                }
                            }
                        }
                        .padding(.top, Spacing.xs)
                    } label: {
                        Label(Format.plural(warnings.count, "warning"), systemImage: "exclamationmark.triangle.fill")
                            .font(.callout.weight(.medium))
                            .foregroundStyle(.orange)
                            .contentShape(Rectangle())
                            .onTapGesture { withAnimation(.easeOut(duration: 0.15)) { showWarnings.toggle() } }
                    }
                    .padding(.horizontal, Spacing.md)
                    .padding(.vertical, Spacing.sm + 2)
                    .groupBox()
                }
            }
        }
    }
}
