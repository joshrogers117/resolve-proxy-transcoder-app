import SwiftUI
import AppKit
import UniformTypeIdentifiers

/// Create, edit and choose output profiles (render format, codec, bitrate,
/// size). Built-ins are read-only; duplicate one to make your own. Codec
/// choices come from DaVinci Resolve itself, so whatever this Resolve can
/// render is offered. Nothing is saved until "Save" / "Use Profile".
struct OutputProfilesEditor: View {
    @Environment(AppState.self) private var appState
    @Environment(\.dismiss) private var dismiss

    @State private var drafts: [OutputProfile] = []
    @State private var highlighted: String?
    @State private var saveError: String?
    @State private var isSaving = false
    @State private var didLoad = false
    @State private var confirmDiscard = false
    @State private var savedNote: String?

    init() {}

    /// Preset state (snapshots / previews): skips the load on appear.
    init(drafts: [OutputProfile], highlighted: String?) {
        _drafts = State(initialValue: drafts)
        _highlighted = State(initialValue: highlighted)
        _didLoad = State(initialValue: true)
    }

    private var formats: [RenderFormatOption] {
        appState.renderOptions ?? RenderFormatOption.offline
    }

    /// The user's profiles differ from what's saved.
    private var hasChanges: Bool { didLoad && drafts != appState.userProfiles }

    private var highlightsActive: Bool { highlighted == appState.selectedProfileID }

    private var highlightedProfile: OutputProfile? {
        guard let highlighted else { return nil }
        return drafts.first { $0.id == highlighted }
            ?? appState.builtinProfiles.first { $0.id == highlighted }
    }

    var body: some View {
        VStack(spacing: 0) {
            HStack(spacing: 0) {
                sidebar
                    .frame(width: 256)
                Divider()
                detail
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            }
            Divider()
            bottomBar
        }
        .frame(minWidth: 740, idealWidth: 760, minHeight: 520, idealHeight: 560)
        .onChange(of: drafts) { _, newDrafts in
            // An edit makes the last save error stale. Adopting the saved
            // (normalized) profiles is not an edit: keep the "Saved" badge.
            if !isSaving && newDrafts != appState.userProfiles {
                saveError = nil
                savedNote = nil
            }
        }
        .confirmationDialog("Discard unsaved profile changes?", isPresented: $confirmDiscard,
                            titleVisibility: .visible) {
            Button("Discard Changes", role: .destructive) { dismiss() }
            Button("Keep Editing", role: .cancel) {}
        } message: {
            Text("Your edits to output profiles haven't been saved.")
        }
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
            .id(id)  // fresh form state per profile (no cross-profile onChange)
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
            if let savedNote, saveError == nil {
                Label(savedNote, systemImage: "checkmark.circle.fill")
                    .font(.caption)
                    .foregroundStyle(.green)
            }
            Spacer()
            Button("Cancel") {
                if hasChanges { confirmDiscard = true } else { dismiss() }
            }
            .keyboardShortcut(.cancelAction)
            if hasChanges && !highlightsActive {
                // Save edits without switching what renders use.
                Button("Save") { save(selecting: nil, close: false) }
                    .disabled(isSaving)
                    .help("Save your profiles; renders keep using \(appState.selectedProfile?.name ?? "the current profile")")
            }
            Button {
                if highlightsActive && !hasChanges {
                    dismiss()
                } else {
                    save(selecting: highlighted, close: true)
                }
            } label: {
                if isSaving {
                    ProgressView().controlSize(.small)
                } else {
                    Text(primaryTitle)
                }
            }
            .keyboardShortcut(.defaultAction)
            .disabled(highlightedProfile == nil || isSaving)
            .help(highlightsActive
                  ? (hasChanges ? "Save your profiles" : "Close")
                  : "Save your profiles and render with the highlighted one")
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

    private var primaryTitle: String {
        if highlightsActive { return hasChanges ? "Save" : "Done" }
        return "Use Profile"
    }

    /// Save the user's profiles. `selecting` nil keeps the active profile
    /// (or the default one if the active profile was just deleted).
    private func save(selecting: String?, close: Bool) {
        let keep = appState.selectedProfileID
        let keepExists = appState.builtinProfiles.contains { $0.id == keep } || drafts.contains { $0.id == keep }
        let target = selecting ?? (keepExists ? keep : OutputProfile.defaultID)
        saveError = nil
        savedNote = nil
        isSaving = true
        Task {
            defer { isSaving = false }
            do {
                try await appState.saveUserProfiles(drafts, selecting: target)
                if close {
                    dismiss()
                } else {
                    // Adopt the saved (normalized) versions as the new baseline.
                    drafts = appState.userProfiles
                    savedNote = "Saved"
                }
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
            Grid(alignment: .leading, horizontalSpacing: Spacing.lg, verticalSpacing: Spacing.sm) {
                specRow("Container", "\(profile.containerLabel) (\(profile.outputExtension))")
                specRow("Codec", [profile.displayCodec, profile.bitrateLabel].compactMap { $0 }.joined(separator: " · "))
                specRow("Raster", profile.rasterLabel)
                specRow("Audio", profile.audioLabel)
                if let lut = profile.lutLabel { specRow("Viewing LUT", lut) }
                specRow("File name", "A001C001.MXF → \(profile.namingExample())")
            }
            .font(.callout)
            Text("Built-in profiles can't be changed. Duplicate this one to adjust its codec, bitrate, size, audio or naming.")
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

private func specRow(_ label: String, _ value: String) -> some View {
    GridRow {
        Text(label).foregroundStyle(.secondary)
        Text(value).textSelection(.enabled)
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

    @State private var showAdvanced: Bool

    init(profile: Binding<OutputProfile>, formats: [RenderFormatOption], live: Bool) {
        _profile = profile
        self.formats = formats
        self.live = live
        // Open the dailies section when the profile already uses it.
        _showAdvanced = State(initialValue: profile.wrappedValue.usesDailiesOptions)
    }

    private var autoAudioName: String { profile.isLongGOP && !profile.isMXF ? "AAC" : "PCM" }

    private var rasterPreview: String {
        let out = profile.previewDimensions(sampleW: 4096, sampleH: 2160)
        let note: String
        if profile.resolution == "source" {
            note = "Unchanged"
        } else if profile.padsToFrame {
            note = "Padded to the exact frame"
        } else {
            note = "Aspect ratio preserved, never upscaled"
        }
        return "Example · 4K DCI (4096×2160) → \(out.width)×\(out.height) · \(note)"
    }

    private var affixProblem: String? {
        let allowed = CharacterSet(charactersIn: "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-")
        for (label, value) in [("Prefix", profile.filenamePrefix), ("Suffix", profile.filenameSuffix)] {
            if value.count > 32 { return "\(label) can be at most 32 characters." }
            if value.unicodeScalars.contains(where: { !allowed.contains($0) }) {
                return "\(label) can only use letters, numbers, . _ and -."
            }
            if value.contains("..") { return "\(label) can't contain “..”." }
        }
        if profile.filenamePrefix.hasPrefix(".") { return "A prefix can't start with “.” (the proxies would be hidden)." }
        if profile.filenameSuffix.hasSuffix(".") { return "A suffix can't end with “.”." }
        return nil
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

            Section {
                Picker("Frame size", selection: $profile.resolution) {
                    Text("Same as source").tag("source")
                    Text("Half (1/2)").tag("half")
                    Text("Quarter (1/4)").tag("quarter")
                    Divider()
                    Text("1080p (1920×1080)").tag("fit_1080p")
                    Text("720p (1280×720)").tag("fit_720p")
                    Divider()
                    Text("Custom max size").tag("custom")
                }
                if profile.resolution == "custom" {
                    LabeledContent("Max size") {
                        HStack(spacing: Spacing.xs) {
                            TextField("Width", value: $profile.maxWidth, format: .number.grouping(.never))
                                .labelsHidden()
                                .multilineTextAlignment(.trailing)
                                .frame(width: 70)
                            Text("×").foregroundStyle(.secondary)
                            TextField("Height", value: $profile.maxHeight, format: .number.grouping(.never))
                                .labelsHidden()
                                .multilineTextAlignment(.trailing)
                                .frame(width: 70)
                        }
                    }
                    if let problem = profile.customSizeProblem {
                        Text(problem)
                            .font(.caption)
                            .foregroundStyle(.red)
                    }
                }
                if profile.supportsPadScaling {
                    Picker("Scaling", selection: $profile.scaleMode) {
                        Text("Fit aspect").tag("fit")
                        Text("Pad to frame").tag("pad")
                    }
                    .pickerStyle(.segmented)
                    if profile.scaleMode == "pad" {
                        Text("Adds letterbox/pillarbox to match exact target frame")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    }
                }
            } header: {
                Text("Raster Size")
            } footer: {
                Text(rasterPreview)
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .monospacedDigit()
            }

            Section("Bitrate & Encoding") {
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
                                    .labelsHidden()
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
                    Text("\(codecLabel) is a fixed-rate codec: its flavor and the frame size set the data rate, so there's no bitrate to choose.")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }

            Section {
                Picker("Channels", selection: $profile.audioChannelMode) {
                    Text("Same as source").tag("same_as_source")
                    Text("Discrete mono tracks").tag("mono_tracks")
                    Text("Ch 1–2 Mono").tag("ch1_2_mono")
                    Text("Stereo mixdown").tag("stereo")
                    Divider()
                    Text("No audio").tag("none")
                }
                if profile.audioChannelMode == "ch1_2_mono" {
                    Text("Exports channels 1 & 2 as discrete mono tracks")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                if profile.exportsAudio {
                    Picker("Codec", selection: $profile.audioCodec) {
                        Text("Automatic (\(autoAudioName))").tag("auto")
                        if !profile.isMXF {
                            Text("AAC").tag("aac")
                        }
                        Text("PCM").tag("lpcm")
                    }
                    if profile.audioIsPCM {
                        Picker("Bit depth", selection: $profile.audioBitDepth) {
                            Text("Automatic").tag(0)
                            Text("16-bit").tag(16)
                            Text("24-bit").tag(24)
                        }
                    }
                    Picker("Sample rate", selection: $profile.audioSampleRate) {
                        Text("Automatic").tag(0)
                        Text("48 kHz").tag(48000)
                        Text("44.1 kHz").tag(44100)
                    }
                }
            } header: {
                Text("Audio")
            } footer: {
                Text("Premiere Pro needs proxies to match the camera original's audio channel layout. Use Discrete Mono Tracks if your camera wraps mono channels in stereo or adaptive tracks.")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }

            Section {
                LabeledContent("Prefix") {
                    // Same HStack layout as Suffix so both placeholders line up
                    // on the trailing edge.
                    HStack(spacing: Spacing.xs) {
                        TextField("Prefix", text: $profile.filenamePrefix, prompt: Text("none").foregroundStyle(.tertiary))
                            .labelsHidden()
                            .multilineTextAlignment(.trailing)
                    }
                    .frame(maxWidth: .infinity, alignment: .trailing)
                }
                LabeledContent("Suffix") {
                    HStack(spacing: Spacing.xs) {
                        if profile.filenameSuffix.isEmpty {
                            Button("+ _Proxy") { profile.filenameSuffix = "_Proxy" }
                                .controlSize(.small)
                                .buttonStyle(.bordered)
                        }
                        TextField("Suffix", text: $profile.filenameSuffix, prompt: Text("none").foregroundStyle(.tertiary))
                            .labelsHidden()
                            .multilineTextAlignment(.trailing)
                    }
                }
                if let problem = affixProblem {
                    Text(problem)
                        .font(.caption)
                        .foregroundStyle(.red)
                }
            } header: {
                Text("File Naming")
            } footer: {
                Text("A001C001.MXF → \(profile.namingExample(sampleStem: "A001C001"))")
                    .font(.system(.caption, design: .monospaced))
                    .foregroundStyle(.secondary)
            }

            // Rows sit directly in the section (not inside a DisclosureGroup)
            // so they get the same dividers and alignment as the rest.
            Section {
                if showAdvanced {
                    LUTPicker(profile: $profile)
                    Picker("Data burn-in", selection: $profile.dataBurnIn) {
                        Text("Default (leave unchanged)").tag("")
                        Text("Off").tag("None")
                        Text("Use project burn-in").tag("Same as project")
                    }
                    TagField(title: "Color space tag", value: $profile.colorSpaceTag,
                             presets: ["Same as Project", "Rec.709", "Rec.709-A"])
                    TagField(title: "Gamma tag", value: $profile.gammaTag,
                             presets: ["Same as Project", "Rec.709-A", "Gamma 2.4"])
                    Text("Leave these on Default for editorial proxies. They're for dailies that need a viewing LUT, burn-ins or tagged color.")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                }
            } header: {
                Button {
                    withAnimation(.easeOut(duration: 0.15)) { showAdvanced.toggle() }
                } label: {
                    HStack(spacing: Spacing.xs) {
                        Image(systemName: "chevron.right")
                            .font(.caption.weight(.semibold))
                            .rotationEffect(.degrees(showAdvanced ? 90 : 0))
                        Text("Advanced / Dailies")
                        Spacer()
                    }
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
            } footer: {
                Text(profile.padsToFrame
                     ? "Frame rate matches the source; Pad adds letterbox or pillarbox to fit the target frame."
                     : "Frame rate and aspect ratio always match the source so Premiere can attach the proxies.")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
        .formStyle(.grouped)
        .onChange(of: profile.bitrateMode) { _, mode in
            if mode == "fixed" && profile.bitrateKbps <= 0 { profile.bitrateKbps = 10_000 }
        }
        .onChange(of: profile.resolution) { _, mode in
            if mode == "custom" && profile.maxWidth == 0 && profile.maxHeight == 0 {
                profile.maxWidth = 1920
                profile.maxHeight = 1080
            } else if mode != "custom" {
                profile.maxWidth = 0
                profile.maxHeight = 0
            }
            if !profile.supportsPadScaling { profile.scaleMode = "fit" }
        }
        .onChange(of: profile.supportsPadScaling) { _, ok in
            // e.g. a custom width or height cleared to 0: no full box to pad.
            if !ok { profile.scaleMode = "fit" }
        }
        .onChange(of: profile.audioCodec) { _, _ in
            // Bit depth only applies to PCM.
            if !profile.audioIsPCM { profile.audioBitDepth = 0 }
        }
        .onChange(of: profile.lutMode) { _, mode in
            if mode != "custom" { profile.lutPath = "" }
        }
        .onChange(of: profile.audioChannelMode) { _, mode in
            if mode == "none" {
                profile.audioBitDepth = 0
                profile.audioSampleRate = 0
            }
        }
    }
}

// MARK: - Viewing LUT

/// None / the camera's per-clip sidecar `.cube` / one custom LUT file.
private struct LUTPicker: View {
    @Binding var profile: OutputProfile

    static let lutExtensions = ["cube", "3dl", "ilut", "olut"]

    /// Resolve's master LUT folder: a relative lutPath lives inside it
    /// (the bridge never resolves one against its working directory).
    static let resolveLUTRoot = "/Library/Application Support/Blackmagic Design/DaVinci Resolve/LUT"

    /// lutPath as an absolute path (relative = inside Resolve's LUT folder).
    private var absoluteLUTPath: String {
        let path = profile.lutPath
        if path.isEmpty || path.hasPrefix("/") { return path }
        if path.hasPrefix("~") { return (path as NSString).expandingTildeInPath }
        return (Self.resolveLUTRoot as NSString).appendingPathComponent(path)
    }

    var body: some View {
        Picker("Viewing LUT", selection: $profile.lutMode) {
            Text("None").tag("none")
            Text("Camera Sidecar (.cube)").tag("sidecar")
            Text("Custom LUT…").tag("custom")
        }
        switch profile.lutMode {
        case "sidecar":
            Text("Applies each clip's matching .cube file (e.g. Sony Venice) if present")
                .font(.caption)
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
                .frame(maxWidth: .infinity, alignment: .leading)
        case "custom":
            LabeledContent("LUT file") {
                HStack(spacing: Spacing.xs) {
                    if profile.lutPath.isEmpty {
                        Text("None chosen")
                            .foregroundStyle(.secondary)
                    } else {
                        Label((profile.lutPath as NSString).lastPathComponent, systemImage: "cube")
                            .lineLimit(1)
                            .truncationMode(.middle)
                            .help(absoluteLUTPath)
                    }
                    Button("Choose…", action: choose)
                        .controlSize(.small)
                    if !profile.lutPath.isEmpty {
                        Button("Clear") { profile.lutPath = "" }
                            .controlSize(.small)
                    }
                }
            }
            if profile.lutPath.isEmpty {
                Text("Choose a .cube, .3dl, .ilut or .olut file.")
                    .font(.caption)
                    .foregroundStyle(.orange)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
        default:
            EmptyView()
        }
    }

    private func choose() {
        let panel = NSOpenPanel()
        panel.title = "Choose a Viewing LUT"
        panel.prompt = "Choose"
        panel.canChooseFiles = true
        panel.canChooseDirectories = false
        panel.allowsMultipleSelection = false
        panel.allowedContentTypes = Self.lutExtensions.compactMap { UTType(filenameExtension: $0) }
        if !profile.lutPath.isEmpty {
            panel.directoryURL = URL(fileURLWithPath: absoluteLUTPath).deletingLastPathComponent()
        }
        if panel.runModal() == .OK, let url = panel.url {
            profile.lutPath = url.path
        }
    }
}

// MARK: - Optional Resolve tag (color space / gamma)

/// A text field with a menu of common Resolve tag names. Empty = leave alone.
private struct TagField: View {
    let title: String
    @Binding var value: String
    let presets: [String]

    var body: some View {
        LabeledContent(title) {
            HStack(spacing: Spacing.xs) {
                TextField(title, text: $value, prompt: Text("Default"))
                    .labelsHidden()
                    .multilineTextAlignment(.trailing)
                Menu {
                    Button("Default (leave alone)") { value = "" }
                    Divider()
                    ForEach(presets, id: \.self) { preset in
                        Button(preset) { value = preset }
                    }
                } label: {
                    Image(systemName: "chevron.up.chevron.down")
                }
                .menuStyle(.borderlessButton)
                .menuIndicator(.hidden)
                .fixedSize()
            }
        }
    }
}
