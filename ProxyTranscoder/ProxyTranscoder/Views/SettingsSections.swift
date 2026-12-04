import SwiftUI
import AppKit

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
                    EmptyView()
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
            }
        }
        .font(.caption)
    }
}

/// The controls used on every run, with per-folder routing and project
/// settings available on demand.
struct RenderSettingsSection: View {
    @Environment(AppState.self) private var appState
    @State private var showOptions = false

    /// Selected cards grouped by the proxy folder they render into.
    private var destinations: [(folder: String, cards: [CardInfo])] {
        guard !appState.isRefreshingPreflight, appState.refreshError == nil,
              appState.outputMode != "custom_root" || appState.customOutputPath != nil else { return [] }
        let grouped = Dictionary(grouping: appState.selectedCards) { $0.proxyFolder ?? "" }
        return grouped
            .map { (folder: $0.key, cards: $0.value.sorted { $0.cardId < $1.cardId }) }
            .sorted { $0.folder < $1.folder }
    }

    private var showRerenderInMainView: Bool {
        appState.selectedCards.contains { ($0.proxyConflictCount ?? 0) > 0 }
    }

    var body: some View {
        @Bindable var state = appState
        VStack(alignment: .leading, spacing: Spacing.sm + 2) {
            if appState.emotionStudiosMode {
                EmotionStudiosPresetSummary()
            } else {
                HStack(spacing: Spacing.sm) {
                    rowLabel("Preset")
                    ProfilePicker()
                    Spacer(minLength: Spacing.sm)
                    Button("Edit Presets…") { appState.showProfilesEditor = true }
                        .help("Edit codec, size, audio and naming (⌥⌘,)")
                        .disabled(!appState.canOpenProfilesEditor)
                }

                if let profile = appState.selectedProfile {
                    Text(profile.compactSummary)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                        .help(profile.summary ?? profile.compactSummary)
                }
            }
            CodecStatusLine()

            Divider()

            HStack(spacing: Spacing.sm) {
                rowLabel("Save to")
                Picker("Proxy destination", selection: $state.outputMode) {
                    Text("Beside Originals").tag("sibling")
                    Text("Custom Folder").tag("custom_root")
                }
                .labelsHidden()
                Spacer(minLength: Spacing.sm)
            }

            if appState.outputMode == "custom_root" {
                customFolderRow
            }

            if showRerenderInMainView {
                rerenderToggle
            }

            DisclosureGroup(optionsTitle, isExpanded: $showOptions) {
                VStack(alignment: .leading, spacing: Spacing.sm) {
                    Picker("Resolve project", selection: $state.resolveProjectMode) {
                        Text("Reuse “Proxy Transcoder”").tag("reuse")
                        Text("New project per run").tag("new")
                    }
                    .fixedSize()

                    if !showRerenderInMainView && (appState.forceRerender
                        || (appState.preflightResult?.clipsProxied ?? 0) > 0
                        || !(appState.preflightResult?.skippedCards ?? []).isEmpty) {
                        rerenderToggle
                    }

                    if destinations.contains(where: { !$0.folder.isEmpty }) {
                        Text("Proxy folders")
                            .font(.caption.weight(.medium))
                            .foregroundStyle(.secondary)
                        ForEach(destinations, id: \.folder) { dest in
                            destinationRow(dest)
                        }
                    }
                }
                .padding(.top, Spacing.sm)
            }
            .font(.callout)
        }
        .padding(Spacing.md)
        .groupBox()
    }

    private var optionsTitle: String {
        if appState.forceRerender && !showRerenderInMainView && !showOptions {
            return "Render Options · Re-render enabled"
        }
        return "Render Options"
    }

    private func rowLabel(_ title: String) -> some View {
        Text(title)
            .font(.callout.weight(.semibold))
            .frame(width: 57, alignment: .leading)
    }

    private var rerenderToggle: some View {
        @Bindable var state = appState
        return Toggle("Re-render proxied clips", isOn: $state.forceRerender)
            .toggleStyle(.checkbox)
            .font(.callout)
            .help(appState.forceRerender
                  ? "Every selected clip renders again. Old proxies are replaced only after the new file verifies."
                  : "Off: clips with a finished proxy are skipped.")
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
                    }
                    .padding(.horizontal, Spacing.md)
                    .padding(.vertical, Spacing.sm + 2)
                }
            }
        }
    }
}
