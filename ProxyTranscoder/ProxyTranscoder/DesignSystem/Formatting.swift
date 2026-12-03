import Foundation

enum Format {
    /// GB → "0.2 GB", "48 GB", "1.3 TB" (decimal units, like Finder and `df`).
    static func gb(_ gb: Double) -> String {
        if gb >= 1_000_000 { return String(format: "%.1f PB", gb / 1_000_000) }
        if gb >= 1000 { return String(format: "%.1f TB", gb / 1000) }
        if gb >= 100 { return String(format: "%.0f GB", gb) }
        return String(format: "%.1f GB", gb)
    }

    /// 23.976 → "23.976", 25 → "25"
    static func fps(_ fps: Double) -> String {
        if fps == fps.rounded() { return "\(Int(fps))" }
        let text = String(format: "%.3f", fps)
        // 29.9999 prints as "30.000": drop the zeros AND a bare trailing dot.
        guard text.contains(".") else { return text }
        return text.replacingOccurrences(of: #"\.?0+$"#, with: "", options: .regularExpression)
    }

    /// Frame size → short raster name, only for sizes that really are that
    /// format: 3840×2160 → "4K", 4096×2160 → "4K DCI", 1920×1080 → "1080p",
    /// 8640 wide → "8.6K"; anything else (1920×800, 4096×1716) → "W×H".
    static func raster(width w: Int, height h: Int) -> String {
        switch (w, h) {
        case (8640, _): return "8.6K"
        case (7680, _): return "8K"
        case (6144, _), (6048, _): return "6K"
        case (4096, 2160): return "4K DCI"
        case (3840, 2160): return "4K"
        case (2048, 1080): return "2K"
        case (_, 1080) where w <= 2048: return "1080p"
        case (_, 720): return "720p"
        default: return "\(w)×\(h)"
        }
    }

    /// "8640x5760" / "8640×5760" → "8.6K"; anything unparseable is returned as-is.
    static func rasterShort(_ resolution: String) -> String {
        let parts = resolution.split(whereSeparator: { $0 == "x" || $0 == "×" || $0 == "X" })
        guard parts.count == 2,
              let w = Int(parts[0].trimmingCharacters(in: .whitespaces)),
              let h = Int(parts[1].trimmingCharacters(in: .whitespaces)) else { return resolution }
        return raster(width: w, height: h)
    }

    /// "/Users/josh/Footage/X" → "~/Footage/X"
    static func path(_ path: String) -> String {
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        if path == home { return "~" }
        if path.hasPrefix(home + "/") { return "~" + path.dropFirst(home.count) }
        return path
    }

    static func plural(_ count: Int, _ word: String, _ pluralWord: String? = nil) -> String {
        "\(count) \(count == 1 ? word : (pluralWord ?? word + "s"))"
    }
}
