import Foundation

// MARK: - Output profile

/// The format, codec, bitrate and size proxies are rendered with. Mirrors
/// `OutputProfile` in output_profiles.py; the bridge validates every profile
/// and fills in the derived fields (family, extension, summary).
struct OutputProfile: Codable, Identifiable, Hashable {
    var id: String
    var name: String
    var format: String
    var codec: String
    var codecLabel: String
    var bitrateMode: String       // auto | fixed | source_height
    var bitrateKbps: Int
    var encodingProfile: String   // "" = Resolve's default
    var resolution: String        // source | half | quarter | fit_1080p | fit_720p | custom
    var audioCodec: String        // auto | aac | lpcm
    var builtin: Bool

    // v2 fields (all default to the original behaviour).
    var maxWidth: Int             // resolution == "custom" only; 0 = no limit
    var maxHeight: Int
    var audioChannelMode: String  // same_as_source | mono_tracks | ch1_2_mono | stereo | none
    var audioBitDepth: Int        // PCM only; 0 = Resolve's default
    var audioSampleRate: Int      // 0 = Resolve's default
    var filenamePrefix: String    // proxy = {prefix}{stem}{suffix}{ext}
    var filenameSuffix: String
    var dataBurnIn: String        // "" | "None" | "Same as project"
    var colorSpaceTag: String     // "" = leave alone
    var gammaTag: String

    // v3 fields (Phase A; default to the original behaviour).
    var scaleMode: String         // fit | pad (pad = exact box, letterbox/pillarbox)
    var lutMode: String           // none | sidecar | custom
    var lutPath: String           // lut_mode == "custom" only

    // Derived by the bridge (output only).
    var family: String?
    var fileExtension: String?
    var summary: String?

    enum CodingKeys: String, CodingKey {
        case id, name, format, codec, builtin, resolution, family, summary
        case codecLabel = "codec_label"
        case bitrateMode = "bitrate_mode"
        case bitrateKbps = "bitrate_kbps"
        case encodingProfile = "encoding_profile"
        case audioCodec = "audio_codec"
        case fileExtension = "extension"
        case maxWidth = "max_width"
        case maxHeight = "max_height"
        case audioChannelMode = "audio_channel_mode"
        case audioBitDepth = "audio_bit_depth"
        case audioSampleRate = "audio_sample_rate"
        case filenamePrefix = "filename_prefix"
        case filenameSuffix = "filename_suffix"
        case dataBurnIn = "data_burn_in"
        case colorSpaceTag = "color_space_tag"
        case gammaTag = "gamma_tag"
        case scaleMode = "scale_mode"
        case lutMode = "lut_mode"
        case lutPath = "lut_path"
    }

    /// Tolerant decoding: an older bridge or a minimal payload (just the
    /// original fields, or even fewer) still decodes, with the same defaults
    /// output_profiles.py uses.
    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        id = try c.decode(String.self, forKey: .id)
        name = try c.decodeIfPresent(String.self, forKey: .name) ?? id
        format = try c.decodeIfPresent(String.self, forKey: .format) ?? "mov"
        codec = try c.decodeIfPresent(String.self, forKey: .codec) ?? "H264"
        codecLabel = try c.decodeIfPresent(String.self, forKey: .codecLabel) ?? ""
        bitrateMode = try c.decodeIfPresent(String.self, forKey: .bitrateMode) ?? "auto"
        bitrateKbps = try c.decodeIfPresent(Int.self, forKey: .bitrateKbps) ?? 0
        encodingProfile = try c.decodeIfPresent(String.self, forKey: .encodingProfile) ?? ""
        resolution = try c.decodeIfPresent(String.self, forKey: .resolution) ?? "source"
        audioCodec = try c.decodeIfPresent(String.self, forKey: .audioCodec) ?? "auto"
        builtin = try c.decodeIfPresent(Bool.self, forKey: .builtin) ?? false
        maxWidth = try c.decodeIfPresent(Int.self, forKey: .maxWidth) ?? 0
        maxHeight = try c.decodeIfPresent(Int.self, forKey: .maxHeight) ?? 0
        audioChannelMode = try c.decodeIfPresent(String.self, forKey: .audioChannelMode) ?? "same_as_source"
        audioBitDepth = try c.decodeIfPresent(Int.self, forKey: .audioBitDepth) ?? 0
        audioSampleRate = try c.decodeIfPresent(Int.self, forKey: .audioSampleRate) ?? 0
        filenamePrefix = try c.decodeIfPresent(String.self, forKey: .filenamePrefix) ?? ""
        filenameSuffix = try c.decodeIfPresent(String.self, forKey: .filenameSuffix) ?? ""
        dataBurnIn = try c.decodeIfPresent(String.self, forKey: .dataBurnIn) ?? ""
        colorSpaceTag = try c.decodeIfPresent(String.self, forKey: .colorSpaceTag) ?? ""
        gammaTag = try c.decodeIfPresent(String.self, forKey: .gammaTag) ?? ""
        scaleMode = try c.decodeIfPresent(String.self, forKey: .scaleMode) ?? "fit"
        lutMode = try c.decodeIfPresent(String.self, forKey: .lutMode) ?? "none"
        lutPath = try c.decodeIfPresent(String.self, forKey: .lutPath) ?? ""
        family = try c.decodeIfPresent(String.self, forKey: .family)
        fileExtension = try c.decodeIfPresent(String.self, forKey: .fileExtension)
        summary = try c.decodeIfPresent(String.self, forKey: .summary)
    }

    static let defaultID = "builtin.h264-auto"
    static let emotionStudiosID = "builtin.emotion-studios"

    /// H.264 / H.265: the only codecs that take a bitrate.
    var isLongGOP: Bool { family == "h264" || family == "h265" }
    /// ProRes / DNx are fixed-rate; an unrecognised codec might take a rate.
    var takesBitrate: Bool { isLongGOP || family == "other" || family == nil }

    var encodingProfileChoices: [String] {
        switch family {
        case "h264": return ["Baseline", "Main", "High"]
        case "h265": return ["Main", "Main10"]
        default: return []
        }
    }

    var isMXF: Bool {
        fileExtension == ".mxf" || format.lowercased().contains("mxf")
    }

    // MARK: Presentation helpers (mirror output_profiles.py)

    /// The proxy file extension, falling back to the container id.
    var outputExtension: String {
        if let ext = fileExtension, !ext.isEmpty { return ext }
        switch format.lowercased() {
        case "mp4": return ".mp4"
        case let f where f.contains("mxf"): return ".mxf"
        default: return ".mov"
        }
    }

    var containerLabel: String {
        switch outputExtension {
        case ".mp4": return "MP4"
        case ".mxf": return "MXF OP1A"
        default: return "QuickTime"
        }
    }

    var displayCodec: String { codecLabel.isEmpty ? codec : codecLabel }

    /// Auto audio is AAC alongside H.264/H.265 in QuickTime/MP4, else PCM
    /// (Resolve's default for ProRes/DNx/MXF). Mirrors `audio_codec_value`.
    var effectiveAudioIsAAC: Bool {
        switch audioCodec {
        case "aac": return true
        case "lpcm": return false
        default: return isLongGOP && !isMXF
        }
    }

    /// Whether bit depth applies (the proxy's audio is PCM).
    var audioIsPCM: Bool { !effectiveAudioIsAAC }

    var exportsAudio: Bool { audioChannelMode != "none" }

    var renamesOutput: Bool { !filenamePrefix.isEmpty || !filenameSuffix.isEmpty }

    /// Pad scaling only applies to a full target box (fit 1080p/720p, or a
    /// custom size with both sides set).
    var supportsPadScaling: Bool {
        switch resolution {
        case "fit_1080p", "fit_720p": return true
        case "custom": return maxWidth > 0 && maxHeight > 0
        default: return false
        }
    }

    /// The box is padded (letterbox/pillarbox) to the exact target frame.
    var padsToFrame: Bool { scaleMode == "pad" && supportsPadScaling }

    var usesLUT: Bool {
        lutMode == "sidecar" || (lutMode == "custom" && !lutPath.isEmpty)
    }

    /// "Sidecar LUT", "Show_LUT.cube", or nil when no LUT is applied.
    var lutLabel: String? {
        switch lutMode {
        case "sidecar": return "Sidecar LUT"
        case "custom" where !lutPath.isEmpty: return (lutPath as NSString).lastPathComponent
        default: return nil
        }
    }

    /// The profile uses any of the dailies-only options (LUT, burn-in,
    /// color tags), so the advanced section opens by default. A file name
    /// prefix/suffix alone (an editorial "_Proxy" profile) doesn't count.
    var usesDailiesOptions: Bool {
        lutMode != "none" || !dataBurnIn.isEmpty || !colorSpaceTag.isEmpty || !gammaTag.isEmpty
    }

    var rasterLabel: String {
        let verb = padsToFrame ? "Pad" : "Fit"
        switch resolution {
        case "source": return "Source size"
        case "half": return "Half size"
        case "quarter": return "Quarter size"
        case "fit_1080p": return "\(verb) 1080p"
        case "fit_720p": return "\(verb) 720p"
        case "custom":
            if maxWidth > 0 && maxHeight > 0 { return "\(verb) \(maxWidth)×\(maxHeight)" }
            if maxWidth > 0 { return "Max \(maxWidth) wide" }
            if maxHeight > 0 { return "Max \(maxHeight) high" }
            return "Custom size"
        default: return resolution
        }
    }

    var channelModeLabel: String {
        switch audioChannelMode {
        case "mono_tracks": return "Mono tracks"
        case "ch1_2_mono": return "Ch 1–2 Mono"
        case "stereo": return "Stereo mix"
        case "none": return "No audio"
        default: return "Source channels"
        }
    }

    /// e.g. "PCM 24-bit 48 kHz · Mono tracks", "AAC · Source channels", "No audio".
    var audioLabel: String {
        guard exportsAudio else { return "No audio" }
        var text = effectiveAudioIsAAC ? "AAC" : "PCM"
        if audioIsPCM && audioBitDepth > 0 { text += " \(audioBitDepth)-bit" }
        if audioSampleRate > 0 {
            let khz = Double(audioSampleRate) / 1000
            text += khz == khz.rounded() ? " \(Int(khz)) kHz" : String(format: " %.1f kHz", khz)
        }
        return "\(text) · \(channelModeLabel)"
    }

    var bitrateLabel: String? {
        guard takesBitrate else { return nil }
        if bitrateMode == "fixed" {
            let mbps = Double(bitrateKbps) / 1000
            return mbps == mbps.rounded() ? "\(Int(mbps)) Mbps" : String(format: "%.1f Mbps", mbps)
        }
        return isLongGOP ? "Auto bitrate" : nil
    }

    /// The proxy file name for a source clip stem: "A001C001_Proxy.mov".
    func namingExample(sampleStem: String = "A001C001") -> String {
        "\(filenamePrefix)\(sampleStem)\(filenameSuffix)\(outputExtension)"
    }

    /// What a source frame size becomes (mirrors `output_dimensions`):
    /// aspect kept, even dimensions, fit/custom modes never upscale.
    func previewDimensions(sampleW: Int = 4096, sampleH: Int = 2160) -> (width: Int, height: Int) {
        let w = sampleW, h = sampleH
        guard w > 0, h > 0 else { return (w, h) }
        func even(_ v: Double) -> Int { max(2, Int((v / 2).rounded()) * 2) }
        switch resolution {
        case "half": return (even(Double(w) / 2), even(Double(h) / 2))
        case "quarter": return (even(Double(w) / 4), even(Double(h) / 4))
        case "fit_1080p", "fit_720p", "custom":
            var box: (Int, Int)
            switch resolution {
            case "fit_1080p": box = (1920, 1080)
            case "fit_720p": box = (1280, 720)
            default: box = (maxWidth, maxHeight)
            }
            if padsToFrame {
                // A preset box turns portrait for portrait footage; a custom
                // W×H stays as typed. A source already inside the box with
                // the box's aspect keeps its own size (never upscaled).
                if resolution != "custom" && h > w && box.0 > box.1 { box = (box.1, box.0) }
                if w <= box.0 && h <= box.1
                    && abs(Double(w) / Double(h) - Double(box.0) / Double(box.1)) <= 0.01 {
                    return (w, h)
                }
                return (box.0, box.1)
            }
            let sw = box.0 > 0 ? Double(box.0) / Double(w) : 1
            let sh = box.1 > 0 ? Double(box.1) / Double(h) : 1
            let scale = min(sw, sh, 1)
            if scale >= 1 { return (w, h) }
            var outW = even(Double(w) * scale), outH = even(Double(h) * scale)
            if box.0 > 0 { outW = min(outW, box.0) }
            if box.1 > 0 { outH = min(outH, box.1) }
            return (outW, outH)
        default:
            return (w, h)
        }
    }

    /// Custom size is valid when at least one side is set and each set side
    /// is even and 64...8192 (same rule the bridge enforces).
    var customSizeProblem: String? {
        guard resolution == "custom" else { return nil }
        if maxWidth == 0 && maxHeight == 0 { return "Set a maximum width or height." }
        for (label, v) in [("Width", maxWidth), ("Height", maxHeight)] where v != 0 {
            if v < 64 || v > 8192 || v % 2 != 0 {
                return "\(label) must be an even number from 64 to 8192."
            }
        }
        return nil
    }

    /// A user copy of this profile with a fresh id.
    func duplicated(name newName: String? = nil) -> OutputProfile {
        var copy = self
        copy.id = "user." + UUID().uuidString.prefix(8).lowercased()
        copy.name = newName ?? "\(name) copy"
        copy.builtin = false
        return copy
    }

    /// JSON object for bridge params (derived fields are ignored there).
    func bridgeObject() -> [String: Any] {
        guard let data = try? JSONEncoder().encode(self),
              let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any]
        else { return ["id": id] }
        return object
    }
}

struct OutputProfilesResponse: Codable {
    let profiles: [OutputProfile]
    let selectedId: String
    let defaultId: String
    let path: String
    let warnings: [String]

    enum CodingKeys: String, CodingKey {
        case profiles, path, warnings
        case selectedId = "selected_id"
        case defaultId = "default_id"
    }
}

// MARK: - Preflight check of the chosen profile

/// Whether this Resolve can render the chosen profile:
/// `ok` (confirmed), `unverified` (Resolve couldn't be asked; checked again
/// when the render starts) or `error` (it can't; render is blocked).
struct ProfileCheck: Codable, Equatable {
    /// var: dropped to "unverified" when Resolve quits after an "ok" check.
    var status: String
    let message: String?
    let profileId: String?
    let profileName: String?
    let formatLabel: String?
    let codecLabel: String?
    let fileExtension: String?
    let summary: String?

    enum CodingKeys: String, CodingKey {
        case status, message, summary
        case profileId = "profile_id"
        case profileName = "profile_name"
        case formatLabel = "format_label"
        case codecLabel = "codec_label"
        case fileExtension = "extension"
    }

    var isError: Bool { status == "error" }
    var isVerified: Bool { status == "ok" }
}

struct ProfileCheckResponse: Codable {
    let profileCheck: ProfileCheck
    let estimatedSizeGb: Double?
    let spaceError: String?
    // Proxy states are re-detected for the new profile's file names, so the
    // counts can change with it (optional: absent on a profile error).
    let clipsToRender: Int?
    let clipsProxied: Int?
    let skippedCards: [SkippedCardInfo]?
    let cards: [CardInfo]?

    enum CodingKeys: String, CodingKey {
        case profileCheck = "profile_check"
        case estimatedSizeGb = "estimated_size_gb"
        case spaceError = "space_error"
        case clipsToRender = "clips_to_render"
        case clipsProxied = "clips_proxied"
        case skippedCards = "skipped_cards"
        case cards
    }
}

// MARK: - What this Resolve can render

struct RenderCodecOption: Codable, Identifiable, Hashable {
    let id: String
    let label: String
    let family: String
    let longGop: Bool

    enum CodingKeys: String, CodingKey {
        case id, label, family
        case longGop = "long_gop"
    }
}

struct RenderFormatOption: Codable, Identifiable, Hashable {
    let id: String
    let label: String
    let fileExtension: String
    let codecs: [RenderCodecOption]

    enum CodingKeys: String, CodingKey {
        case id, label, codecs
        case fileExtension = "extension"
    }

    /// Used when Resolve isn't running: the containers a proxy may use.
    static let offline: [RenderFormatOption] = [
        RenderFormatOption(id: "mov", label: "QuickTime", fileExtension: ".mov", codecs: []),
        RenderFormatOption(id: "mp4", label: "MP4", fileExtension: ".mp4", codecs: []),
        RenderFormatOption(id: "mxf_op1a", label: "MXF OP1A", fileExtension: ".mxf", codecs: []),
    ]
}

struct RenderOptionsResponse: Codable {
    let formats: [RenderFormatOption]
    let resolveVersion: String?

    enum CodingKeys: String, CodingKey {
        case formats
        case resolveVersion = "resolve_version"
    }
}
