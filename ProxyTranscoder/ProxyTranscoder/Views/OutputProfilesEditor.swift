import SwiftUI

/// Create, edit and choose output profiles (render format, codec, bitrate,
/// size). Built-ins are read-only; duplicate one to make your own. Codec
/// choices come from DaVinci Resolve itself, so whatever this Resolve can
/// render is offered. Nothing is saved until "Use Profile".
struct OutputProfilesEditor: View {
    @Environment(AppState.self) private var appState
    @Environment(\.dismiss) private var dismiss

    @State private var drafts: [OutputProfile] = []
    @State private var highlighted: String?
    @State private var saveError: String?
    @State private var isSaving = false
    @State private var didLoad = false

    private var formats: [RenderFormatOption] {
        appState.renderOptions ?? RenderFormatOption.offline
    }

    private var highlightedProfile: OutputProfile? {
        guard let highlighted else { return nil }
        return drafts.first { $0.id == highlighted }
            ?? appState.builtinProfiles.first { $0.id == highlighted }
    }

    var body: some View {
        VStack(spacing: 0) {
            HStack(spacing: 0) {
                sidebar
                    .frame(width: 240)
                Divider()
                detail
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            }
            Divider()
            bottomBar
        }
        .frame(minWidth: 800, idealWidth: 840, minHeight: 540, idealHeight: 580)
        .task {
            guard !didLoad else { return }
            didLoad = true
            drafts = appState.userProfiles
            highlighted = appState.selectedProfileID
            await appState.loadRenderOptions()
        }
    }

    // MARK: Sidebar

    private var sidebar: some View {
        List(selection: $highlighted) {
            Section("Built-in") {
                ForEach(appState.builtinProfiles) { profile in
                    row(profile).tag(profile.id)
                }
            }
            Section("Your Profiles") {
                ForEach(drafts) { profile in
                    row(profile).tag(profile.id)
                }
                if drafts.isEmpty {
                    Text("Duplicate a profile to make your own.")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
            }
        }
        .listStyle(.sidebar)
        .safeAreaInset(edge: .bottom, spacing: 0) {
            HStack(spacing: Spacing.sm) {
                Button {
                    addProfile(from: highlightedProfile ?? appState.selectedProfile, name: "New Profile")
                } label: {
                    Image(systemName: "plus")
                }
                .help("New profile based on the highlighted one")

                Button {
                    if let source = highlightedProfile { addProfile(from: source, name: nil) }
                } label: {
                    Image(systemName: "plus.square.on.square")
                }
                .help("Duplicate")
                .disabled(highlightedProfile == nil)

                Button {
                    deleteHighlighted()
                } label: {
                    Image(systemName: "minus")
                }
                .help("Delete")
                .disabled(!drafts.contains { $0.id == highlighted })

                Spacer()
            }
            .buttonStyle(.borderless)
            .padding(Spacing.sm)
            .background(.bar)
        }
    }

    private func row(_ profile: OutputProfile) -> some View {
        HStack(spacing: Spacing.xs) {
            if profile.builtin {
                Image(systemName: "lock.fill")
                    .font(.caption2)
                    .foregroundStyle(.tertiary)
            }
            Text(profile.name)
                .lineLimit(1)
            Spacer()
            if profile.id == appState.selectedProfileID {
                Image(systemName: "checkmark")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .help("Used for renders now")
            }
        }
    }

    private func addProfile(from source: OutputProfile?, name: String?) {
        guard let source else { return }
        let copy = source.duplicated(name: name)
        drafts.append(copy)
        highlighted = copy.id
    }

    private func deleteHighlighted() {
        guard let id = highlighted, let index = drafts.firstIndex(where: { $0.id == id }) else { return }
        drafts.remove(at: index)
        highlighted = appState.selectedProfileID == id ? OutputProfile.defaultID : appState.selectedProfileID
    }

    // MARK: Detail

    @ViewBuilder
    private var detail: some View {
        if let id = highlighted, let index = drafts.firstIndex(where: { $0.id == id }) {
            ProfileForm(
                profile: $drafts[index],
                formats: formats,
                live: appState.renderOptions != nil
            )
        } else if let profile = highlightedProfile {
            BuiltinProfileDetail(profile: profile) {
                addProfile(from: profile, name: nil)
            }
        } else {
            ContentUnavailableView("Choose a profile", systemImage: "slider.horizontal.3")
        }
    }

    // MARK: Bottom bar

    private var bottomBar: some View {
        HStack(spacing: Spacing.md) {
            resolveStatus
            if let saveError {
                Label(saveError, systemImage: "xmark.octagon.fill")
                    .font(.caption)
                    .foregroundStyle(.red)
                    .lineLimit(3)
                    .fixedSize(horizontal: false, vertical: true)
            }
            Spacer()
            Button("Cancel") { dismiss() }
                .keyboardShortcut(.cancelAction)
            Button {
                save()
            } label: {
                if isSaving {
                    ProgressView().controlSize(.small)
                } else {
                    Text("Use Profile")
                }
            }
            .keyboardShortcut(.defaultAction)
            .disabled(highlightedProfile == nil || isSaving)
            .help("Save your profiles and render with the highlighted one")
        }
        .padding(.horizontal, Spacing.lg)
        .padding(.vertical, Spacing.md)
    }

    @ViewBuilder
    private var resolveStatus: some View {
        if appState.isLoadingRenderOptions {
            HStack(spacing: Spacing.xs) {
                ProgressView().controlSize(.small)
                Text("Asking Resolve for its codecs…")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
        } else if let error = appState.renderOptionsError, appState.renderOptions == nil {
            HStack(spacing: Spacing.xs) {
                Label("Codecs can't be changed until Resolve is open. \(error)",
                      systemImage: "exclamationmark.triangle.fill")
                    .font(.caption)
                    .foregroundStyle(.orange)
                    .lineLimit(2)
                Button("Retry") {
                    Task { await appState.loadRenderOptions() }
                }
                .controlSize(.small)
            }
        } else if appState.renderOptions != nil {
            Label("Codecs listed by DaVinci Resolve", systemImage: "checkmark.circle")
                .font(.caption)
                .foregroundStyle(.secondary)
        }
    }

    private func save() {
        guard let selecting = highlighted else { return }
        saveError = nil
        isSaving = true
        Task {
            defer { isSaving = false }
            do {
                try await appState.saveUserProfiles(drafts, selecting: selecting)
                dismiss()
            } catch {
                saveError = error.localizedDescription
            }
        }
    }
}

// MARK: - Built-in (read-only)

private struct BuiltinProfileDetail: View {
    let profile: OutputProfile
    let duplicate: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: Spacing.md) {
            HStack(spacing: Spacing.sm) {
                Image(systemName: "lock.fill")
                    .foregroundStyle(.secondary)
                Text(profile.name)
                    .font(.title2)
                    .fontWeight(.semibold)
            }
            if let summary = profile.summary {
                Text(summary)
                    .foregroundStyle(.secondary)
                    .textSelection(.enabled)
            }
            Text("Built-in profiles can't be changed. Duplicate this one to adjust its codec, bitrate or size.")
                .font(.callout)
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
            Button("Duplicate to Edit", action: duplicate)
                .buttonStyle(.bordered)
            Spacer()
        }
        .padding(Spacing.xl)
        .frame(maxWidth: .infinity, alignment: .leading)
    }
}

// MARK: - Editable profile

private struct ProfileForm: View {
    @Binding var profile: OutputProfile
    let formats: [RenderFormatOption]
    /// True when `formats` came from Resolve (codecs available).
    let live: Bool

    private static func norm(_ s: String) -> String {
        s.lowercased().filter { $0.isLetter || $0.isNumber }
    }

    private var currentFormat: RenderFormatOption? {
        formats.first { $0.id == profile.format }
            ?? formats.first { Self.norm($0.id) == Self.norm(profile.format) }
    }

    private func codecMatches(_ option: RenderCodecOption) -> Bool {
        option.id == profile.codec
            || Self.norm(option.id) == Self.norm(profile.codec)
            || (!profile.codecLabel.isEmpty && Self.norm(option.label) == Self.norm(profile.codecLabel))
    }

    private var codecs: [RenderCodecOption] { currentFormat?.codecs ?? [] }
    private var currentCodec: RenderCodecOption? { codecs.first(where: codecMatches) }
    private var codecLabel: String { profile.codecLabel.isEmpty ? profile.codec : profile.codecLabel }

    private var formatSelection: Binding<String> {
        Binding(
            get: { currentFormat?.id ?? profile.format },
            set: { newID in
                profile.format = newID
                guard let format = formats.first(where: { $0.id == newID }) else { return }
                profile.fileExtension = format.fileExtension
                // Keep the codec if the new container offers it, else pick one.
                if live, !format.codecs.isEmpty, !format.codecs.contains(where: codecMatches) {
                    let pick = format.codecs.first { $0.family == profile.family }
                        ?? format.codecs.first { $0.longGop }
                        ?? format.codecs[0]
                    choose(pick)
                }
                if profile.isMXF && profile.audioCodec == "aac" { profile.audioCodec = "auto" }
            }
        )
    }

    private var codecSelection: Binding<String> {
        Binding(
            get: { currentCodec?.id ?? profile.codec },
            set: { newID in
                if let option = codecs.first(where: { $0.id == newID }) { choose(option) }
            }
        )
    }

    private func choose(_ option: RenderCodecOption) {
        profile.codec = option.id
        profile.codecLabel = option.label
        profile.family = option.family
        if !profile.encodingProfileChoices.contains(profile.encodingProfile) {
            profile.encodingProfile = ""
        }
    }

    private var mbps: Binding<Double> {
        Binding(
            get: { Double(profile.bitrateKbps) / 1000 },
            set: { profile.bitrateKbps = Int(($0 * 1000).rounded()) }
        )
    }

    var body: some View {
        Form {
            Section {
                TextField("Name", text: $profile.name)
            }

            Section("Format") {
                Picker("Container", selection: formatSelection) {
                    ForEach(formats) { format in
                        Text(format.label).tag(format.id)
                    }
                    if currentFormat == nil {
                        Text(profile.format).tag(profile.format)
                    }
                }

                if live, currentFormat != nil, !codecs.isEmpty {
                    Picker("Codec", selection: codecSelection) {
                        ForEach(codecs) { codec in
                            Text(codec.label).tag(codec.id)
                        }
                        if currentCodec == nil {
                            Text("\(codecLabel) (not offered)").tag(profile.codec)
                        }
                    }
                    if currentCodec == nil {
                        Text("This Resolve doesn't offer \(codecLabel) in \(currentFormat?.label ?? profile.format). Pick another codec.")
                            .font(.caption)
                            .foregroundStyle(.red)
                    }
                } else {
                    LabeledContent("Codec", value: codecLabel)
                    Text("Open DaVinci Resolve to choose from the codecs it can render.")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
            }

            Section("Bitrate") {
                if profile.takesBitrate {
                    Picker("Bitrate", selection: $profile.bitrateMode) {
                        Text("Auto").tag("auto")
                        Text("Fixed").tag("fixed")
                    }
                    .pickerStyle(.segmented)

                    switch profile.bitrateMode {
                    case "fixed":
                        LabeledContent("Target") {
                            HStack(spacing: Spacing.xs) {
                                TextField("Mbps", value: mbps, format: .number.precision(.fractionLength(0...1)))
                                    .multilineTextAlignment(.trailing)
                                    .frame(width: 80)
                                Text("Mbps")
                                    .foregroundStyle(.secondary)
                            }
                        }
                        Text("0.5 to 400 Mbps.")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    default:
                        Text(profile.isLongGOP
                             ? "8 to 20 Mbps, by frame size and frame rate."
                             : "Resolve's default for this codec.")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    }

                    if !profile.encodingProfileChoices.isEmpty {
                        Picker("Encoding profile", selection: $profile.encodingProfile) {
                            Text("Automatic").tag("")
                            ForEach(profile.encodingProfileChoices, id: \.self) { choice in
                                Text(choice).tag(choice)
                            }
                        }
                    }
                } else {
                    Text("\(codecLabel) is a fixed-rate codec: its flavour and the frame size set the data rate.")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
            }

            Section {
                Picker("Frame size", selection: $profile.resolution) {
                    Text("Same as source").tag("source")
                    Text("Half").tag("half")
                    Text("Quarter").tag("quarter")
                }
                Picker("Audio", selection: $profile.audioCodec) {
                    Text("Automatic").tag("auto")
                    if !profile.isMXF {
                        Text("AAC").tag("aac")
                    }
                    Text("PCM").tag("lpcm")
                }
            } header: {
                Text("Picture and Sound")
            } footer: {
                Text("Frame rate, aspect ratio and file names always match the source so Premiere can attach the proxies. Automatic audio is AAC with H.264/H.265 in QuickTime or MP4, PCM otherwise.")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
        .formStyle(.grouped)
        .onChange(of: profile.bitrateMode) { _, mode in
            if mode == "fixed" && profile.bitrateKbps <= 0 { profile.bitrateKbps = 10_000 }
        }
    }
}
