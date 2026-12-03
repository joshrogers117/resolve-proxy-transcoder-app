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
    var bitrateMode: String       // auto | fixed
    var bitrateKbps: Int
    var encodingProfile: String   // "" = Resolve's default
    var resolution: String        // source | half | quarter
    var audioCodec: String        // auto | aac | lpcm
    var builtin: Bool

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
    }

    static let defaultID = "builtin.h264-auto"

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
    let status: String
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

    enum CodingKeys: String, CodingKey {
        case profileCheck = "profile_check"
        case estimatedSizeGb = "estimated_size_gb"
        case spaceError = "space_error"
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
