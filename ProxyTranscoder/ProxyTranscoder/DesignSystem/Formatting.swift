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
        return text.replacingOccurrences(of: #"0+$"#, with: "", options: .regularExpression)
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
