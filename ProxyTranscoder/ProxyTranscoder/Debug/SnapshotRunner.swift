import SwiftUI
import AppKit

/// `--snapshot-dir <dir>`: renders the main screens with realistic sample
/// data to 2x PNGs (dark and light) and quits. No Python bridge, no Resolve.
@MainActor
enum SnapshotRunner {
    /// The value after `--snapshot-dir`, if the app was launched with it.
    nonisolated static var requestedDirectory: String? {
        let args = CommandLine.arguments
        guard let index = args.firstIndex(of: "--snapshot-dir"), index + 1 < args.count else { return nil }
        return args[index + 1]
    }

    static func renderAll(to directory: String) {
        // An active app + key window, so prominent buttons and progress bars
        // paint in the accent color instead of the inactive gray.
        NSApp.setActivationPolicy(.regular)
        NSApp.activate(ignoringOtherApps: true)
        RunLoop.main.run(until: Date().addingTimeInterval(0.4))
        for window in NSApp.windows { window.orderOut(nil) }

        let dir = URL(fileURLWithPath: (directory as NSString).expandingTildeInPath)
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)

        var shots: [(String, AnyView, CGSize, NSAppearance.Name, Bool)] = []
        let idle = SampleData.idleState()
        let ready = SampleData.readyState()
        let rendering = SampleData.renderingState()
        let results = SampleData.resultsState()
        let reorg = SampleData.reorganizeState()

        shots.append(("01_idle_dark", window(idle), CGSize(width: 580, height: 740), .darkAqua, true))
        shots.append(("01_idle_light", window(idle), CGSize(width: 580, height: 740), .aqua, true))
        shots.append(("02_ready_dark", window(ready), CGSize(width: 580, height: 740), .darkAqua, true))
        shots.append(("02_ready_light", window(ready), CGSize(width: 580, height: 740), .aqua, true))
        let editorProfiles = SampleData.editorDrafts()
        shots.append(("03_profile_editor_dark",
                      AnyView(OutputProfilesEditor(drafts: editorProfiles, highlighted: editorProfiles.first?.id)
                        .environment(ready).ignoresSafeArea()),
                      CGSize(width: 780, height: 580), .darkAqua, false))
        let dailies = SampleData.dailiesProfile()
        shots.append(("03b_profile_editor_dailies_dark",
                      AnyView(OutputProfilesEditor(drafts: editorProfiles + [dailies], highlighted: dailies.id)
                        .environment(ready).ignoresSafeArea()),
                      CGSize(width: 780, height: 1180), .darkAqua, false))
        shots.append(("04_reorganize_dark", AnyView(ReorganizeView().environment(reorg).ignoresSafeArea()),
                      CGSize(width: 640, height: 580), .darkAqua, false))
        let clockReorg = SampleData.reorganizeClockResetState()
        shots.append(("04b_reorganize_clock_warning_dark",
                      AnyView(ReorganizeView().environment(clockReorg).ignoresSafeArea()),
                      CGSize(width: 640, height: 720), .darkAqua, false))
        shots.append(("05_rendering_dark", window(rendering), CGSize(width: 580, height: 680), .darkAqua, true))
        shots.append(("06_results_dark", window(results), CGSize(width: 580, height: 680), .darkAqua, true))
        shots.append(("06b_results_cancelled_dark", window(SampleData.resultsCancelledState()),
                      CGSize(width: 580, height: 680), .darkAqua, true))
        let inspected = SampleData.inspectorState()
        shots.append(("07_card_clips_popover_dark",
                      AnyView(CardInspectorSheet(cardSource: SampleData.inspectedCardSource)
                        .environment(inspected).ignoresSafeArea()),
                      CGSize(width: 600, height: 500), .darkAqua, false))

        for (name, view, size, appearance, toolbar) in shots {
            let url = dir.appendingPathComponent("\(name).png")
            // The profile editor scrolls to its Raster / Audio / Naming sections
            // (the dailies shot further, to the expanded LUT controls).
            let scroll: CGFloat?
            if name.hasPrefix("03b_") {
                scroll = 215
            } else if name.contains("profile_editor") {
                scroll = 395
            } else {
                scroll = nil
            }
            if let data = render(view, size: size, appearance: appearance, withToolbar: toolbar, scrollTo: scroll) {
                do {
                    try data.write(to: url)
                    print("wrote \(url.path) (\(data.count / 1024) KB)")
                } catch {
                    print("failed to write \(url.path): \(error)")
                }
            } else {
                print("failed to render \(name)")
            }
        }
    }

    private static func window(_ state: AppState) -> AnyView {
        AnyView(ContentView().environment(state))
    }

    /// Renders `view` in an offscreen titled window (so materials, vibrancy
    /// and the unified toolbar paint) and captures it at 2x.
    private static func render(_ view: AnyView, size: CGSize, appearance: NSAppearance.Name,
                               withToolbar: Bool, scrollTo: CGFloat? = nil) -> Data? {
        let hosting = NSHostingView(rootView: view)
        let style: NSWindow.StyleMask = [.titled, .closable, .miniaturizable, .resizable, .fullSizeContentView]
        let window = SnapshotWindow(contentRect: NSRect(origin: .zero, size: size),
                              styleMask: style, backing: .buffered, defer: false)
        window.appearance = NSAppearance(named: appearance)
        window.isReleasedWhenClosed = false
        window.titleVisibility = .hidden
        if withToolbar {
            hosting.sceneBridgingOptions = [.toolbars]
            window.toolbarStyle = .unified
            window.toolbar = NSToolbar(identifier: "snapshot")
        } else {
            // Sheet-style shot: no title bar, no traffic lights.
            window.titlebarAppearsTransparent = true
            for button in [NSWindow.ButtonType.closeButton, .miniaturizeButton, .zoomButton] {
                window.standardWindowButton(button)?.isHidden = true
            }
            hosting.sceneBridgingOptions = []
        }
        window.contentView = hosting
        // On screen but fully transparent, so it can be the key window
        // (offscreen windows paint as inactive).
        let origin = NSScreen.main?.visibleFrame.origin ?? .zero
        window.setFrame(NSRect(origin: origin, size: size), display: false)
        window.alphaValue = 0
        window.makeKeyAndOrderFront(nil)
        window.orderFrontRegardless()

        // Let SwiftUI lay out, run onAppear and paint materials.
        for _ in 0..<6 {
            hosting.layoutSubtreeIfNeeded()
            window.displayIfNeeded()
            RunLoop.main.run(until: Date().addingTimeInterval(0.12))
        }

        if let scrollTo, let scrollView = largestScrollView(in: hosting) {
            scrollView.contentView.scroll(to: NSPoint(x: 0, y: scrollTo))
            scrollView.reflectScrolledClipView(scrollView.contentView)
            for _ in 0..<3 {
                window.displayIfNeeded()
                RunLoop.main.run(until: Date().addingTimeInterval(0.12))
            }
        }

        // Capture the whole frame view (title bar + toolbar + content).
        guard let frameView = window.contentView?.superview ?? window.contentView else { return nil }
        let bounds = frameView.bounds
        let scale: CGFloat = 2
        guard let rep = NSBitmapImageRep(
            bitmapDataPlanes: nil,
            pixelsWide: Int(bounds.width * scale), pixelsHigh: Int(bounds.height * scale),
            bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false,
            colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0
        ) else { return nil }
        rep.size = bounds.size

        // Opaque window background first so nothing is transparent.
        if let context = NSGraphicsContext(bitmapImageRep: rep) {
            NSGraphicsContext.saveGraphicsState()
            NSGraphicsContext.current = context
            window.appearance?.performAsCurrentDrawingAppearance {
                NSColor.windowBackgroundColor.setFill()
                NSRect(origin: .zero, size: bounds.size).fill()
            }
            NSGraphicsContext.restoreGraphicsState()
        }
        frameView.cacheDisplay(in: bounds, to: rep)
        window.orderOut(nil)
        window.close()
        return rep.representation(using: .png, properties: [:])
    }
}

/// Always reports itself as key so controls paint in their active colors
/// (a CLI-launched app usually isn't allowed to activate).
private final class SnapshotWindow: NSWindow {
    override var isKeyWindow: Bool { true }
    override var isMainWindow: Bool { true }
    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { true }
}

/// The scroll view with the tallest document (the profile form, not the sidebar).
@MainActor
private func largestScrollView(in view: NSView) -> NSScrollView? {
    var best: NSScrollView?
    var bestHeight: CGFloat = 0
    func visit(_ v: NSView) {
        if let sv = v as? NSScrollView, let doc = sv.documentView,
           doc.frame.height - sv.contentView.bounds.height > bestHeight {
            best = sv
            bestHeight = doc.frame.height - sv.contentView.bounds.height
        }
        v.subviews.forEach(visit)
    }
    visit(view)
    return best
}

// MARK: - Sample data

@MainActor
private enum SampleData {
    static let root = "/Volumes/SHUTTLE_02/RS_2611_Northwind_Launch"

    static func decode<T: Decodable>(_ type: T.Type, _ object: Any) -> T {
        let data = try! JSONSerialization.data(withJSONObject: object)
        return try! JSONDecoder().decode(T.self, from: data)
    }

    static let builtinProfilesJSON = #"""
    [{"id":"builtin.h264-auto","name":"H.264 (auto bitrate)","format":"mov","codec":"H264","codec_label":"H.264","bitrate_mode":"auto","resolution":"source","audio_codec":"auto","builtin":true,"family":"h264","extension":".mov"},
     {"id":"builtin.h265-auto","name":"H.265 (auto bitrate)","format":"mov","codec":"H265","codec_label":"H.265","bitrate_mode":"auto","resolution":"source","audio_codec":"auto","builtin":true,"family":"h265","extension":".mov"},
     {"id":"builtin.prores-proxy","name":"ProRes 422 Proxy","format":"mov","codec":"ProRes422P","codec_label":"Apple ProRes 422 Proxy","resolution":"source","audio_codec":"auto","builtin":true,"family":"prores","extension":".mov"},
     {"id":"builtin.prores-lt","name":"ProRes 422 LT","format":"mov","codec":"ProRes422LT","codec_label":"Apple ProRes 422 LT","resolution":"source","audio_codec":"auto","builtin":true,"family":"prores","extension":".mov"},
     {"id":"builtin.prores-proxy-1080p","name":"ProRes 422 Proxy (1080p)","format":"mov","codec":"ProRes422P","codec_label":"Apple ProRes 422 Proxy","resolution":"fit_1080p","audio_codec":"lpcm","builtin":true,"audio_bit_depth":24,"audio_sample_rate":48000,"filename_suffix":"_Proxy","family":"prores","extension":".mov","summary":"QuickTime · Apple ProRes 422 Proxy · fit 1080p · PCM 24-bit 48 kHz · <clip>_Proxy"},
     {"id":"builtin.h264-1080p-proxy","name":"H.264 1080p (_Proxy)","format":"mov","codec":"H264","codec_label":"H.264","resolution":"fit_1080p","audio_codec":"auto","builtin":true,"filename_suffix":"_Proxy","family":"h264","extension":".mov"},
     {"id":"user.offline720","name":"Premiere Offline 720 (mono)","format":"mov","codec":"ProRes422P","codec_label":"Apple ProRes 422 Proxy","resolution":"custom","max_width":1280,"max_height":720,"audio_codec":"lpcm","builtin":false,"audio_channel_mode":"mono_tracks","audio_bit_depth":24,"audio_sample_rate":48000,"filename_prefix":"","filename_suffix":"_PX","data_burn_in":"None","scale_mode":"fit","lut_mode":"none","lut_path":"","family":"prores","extension":".mov"}]
    """#

    static func profiles() -> [OutputProfile] {
        try! JSONDecoder().decode([OutputProfile].self, from: Data(builtinProfilesJSON.utf8))
    }

    static func editorDrafts() -> [OutputProfile] {
        profiles().filter { !$0.builtin }
    }

    /// A Venice dailies profile using every Phase A–C option.
    static func dailiesProfile() -> OutputProfile {
        let json = #"""
        {"id":"user.venice-dailies","name":"Venice Dailies (ProRes Proxy, LUT)","format":"mov","codec":"ProRes422P","codec_label":"Apple ProRes 422 Proxy","resolution":"fit_1080p","scale_mode":"pad","audio_codec":"lpcm","audio_channel_mode":"ch1_2_mono","audio_bit_depth":24,"audio_sample_rate":48000,"filename_suffix":"_DLY","data_burn_in":"Same as project","color_space_tag":"Rec.709","gamma_tag":"Gamma 2.4","lut_mode":"sidecar","lut_path":"","builtin":false,"family":"prores","extension":".mov"}
        """#
        return try! JSONDecoder().decode(OutputProfile.self, from: Data(json.utf8))
    }

    static func clip(_ name: String, res: String, fps: Double, ch: Int, codec: String,
                     proxy: String = "missing", folder: String) -> [String: Any] {
        let ext = (name as NSString).pathExtension
        return ["filename": name, "path": "\(folder)/\(name)", "extension": ".\(ext.lowercased())",
                "resolution": res, "fps": fps, "audio_channels": ch, "codec": codec,
                "duration_sec": 42.0, "proxy_state": proxy]
    }

    static func card(id: String, camera: String, type: String, folder: String, clips: [[String: Any]],
                     confidence: String = "definitive", needsReview: Bool = false, reason: String? = nil,
                     proxyFolder: String) -> [String: Any] {
        let proxied = clips.filter { ($0["proxy_state"] as? String) == "ok" }.count
        let status = proxied == 0 ? "none" : (proxied == clips.count ? "complete" : "partial")
        var dict: [String: Any] = [
            "card_id": id, "card_path": folder, "source": folder,
            "camera_type": type, "camera_label": camera,
            "clip_count": clips.count, "already_proxied": proxied == clips.count,
            "proxied_count": proxied, "clips": clips,
            "proxy_status": status, "proxy_folder": proxyFolder, "proxy_bad_count": 0,
            "needs_review": needsReview,
            "detection": ["confidence": confidence, "camera_type": type, "camera_label": camera,
                          "evidence": [], "candidates": []],
        ]
        if let reason { dict["review_reason"] = reason; dict["suggested_label"] = camera }
        return dict
    }

    static func sampleCards() -> [[String: Any]] {
        let day = "\(root)/20261118/Videos"
        func clips(_ prefix: String, _ n: Int, res: String, fps: Double, ch: Int, codec: String,
                   ext: String, proxied: Int = 0, folder: String) -> [[String: Any]] {
            (1...n).map { i in
                clip(String(format: "%@%03d.%@", prefix, i, ext), res: res, fps: fps, ch: ch,
                     codec: codec, proxy: i <= proxied ? "ok" : "missing", folder: folder)
            }
        }
        let venice = "\(day)/Venice2/A999"
        let fx6a = "\(day)/FX6/B001"
        let fx6b = "\(day)/FX6/B006"
        let z7 = "\(day)/Z7II/C002"
        let unk = "\(root)/20261118/Misc/Phone_BRoll"
        return [
            card(id: "A999", camera: "Venice2", type: "Venice2", folder: venice,
                 clips: clips("A999C0", 7, res: "8640x5760", fps: 23.976, ch: 4, codec: "X-OCN XT", ext: "mxf", folder: venice),
                 proxyFolder: "\(day)/Venice2_Proxy"),
            card(id: "A998", camera: "Venice2", type: "Venice2", folder: "\(day)/Venice2/A998",
                 clips: clips("A998C0", 12, res: "8640x5760", fps: 23.976, ch: 4, codec: "X-OCN XT", ext: "mxf",
                              proxied: 5, folder: "\(day)/Venice2/A998"),
                 proxyFolder: "\(day)/Venice2_Proxy"),
            card(id: "B001", camera: "FX6", type: "FX6", folder: fx6a,
                 clips: clips("B001C0", 18, res: "3840x2160", fps: 23.976, ch: 8, codec: "XAVC S-I", ext: "MP4",
                              proxied: 18, folder: fx6a),
                 proxyFolder: "\(day)/FX6_Proxy"),
            card(id: "B006", camera: "FX6", type: "FX6", folder: fx6b,
                 clips: clips("B006C0", 9, res: "3840x2160", fps: 23.976, ch: 8, codec: "XAVC S-I", ext: "MP4", folder: fx6b),
                 proxyFolder: "\(day)/FX6_Proxy"),
            card(id: "C002", camera: "Z7II", type: "Z7II", folder: z7,
                 clips: clips("DSC_0", 6, res: "3840x2160", fps: 25, ch: 2, codec: "H.264", ext: "MOV", folder: z7),
                 confidence: "strong", proxyFolder: "\(day)/Z7II_Proxy"),
            card(id: "Phone_BRoll", camera: "Unidentified", type: "Unknown", folder: unk,
                 clips: clips("IMG_40", 4, res: "1920x1080", fps: 29.97, ch: 2, codec: "HEVC", ext: "MOV", folder: unk),
                 confidence: "unresolved", needsReview: true, reason: "unidentified-camera",
                 proxyFolder: "\(root)/20261118/Misc/Phone_BRoll_Proxy"),
        ]
    }

    static func preflight(cards: [[String: Any]]) -> [String: Any] {
        [
            "passed": true, "warnings": [
                "C002: 6 clips are H.264 Long-GOP; Resolve decodes them more slowly than intra codecs.",
            ],
            "errors": [], "space_error": NSNull(),
            "profile_check": ["status": "ok", "message": "Resolve can render QuickTime Apple ProRes 422 Proxy."],
            // Selected cards (B001 is unticked): 7 + 12 + 9 + 6 + 4 = 38 clips,
            // 5 of A998's already proxied → 33 to render.
            "total_clips": 38, "clips_to_render": 33, "clips_proxied": 5, "total_cards": cards.count,
            "estimated_size_gb": 18.4, "available_size_gb": 1340.0,
            "camera_summary": ["Venice2": 19, "FX6": 27, "Z7II": 6, "Unidentified": 4],
            "cards": cards, "output_path": "\(root)/20261118/Videos",
            // B001 (fully proxied) is unticked, so nothing selected is skipped.
            "skipped_cards": [] as [Any],
        ]
    }

    static func renderOptions() -> [RenderFormatOption] {
        func c(_ id: String, _ label: String, _ family: String, _ gop: Bool) -> RenderCodecOption {
            RenderCodecOption(id: id, label: label, family: family, longGop: gop)
        }
        let mov = [c("H264", "H.264", "h264", true), c("H265", "H.265", "h265", true),
                   c("ProRes422P", "Apple ProRes 422 Proxy", "prores", false),
                   c("ProRes422LT", "Apple ProRes 422 LT", "prores", false),
                   c("ProRes422", "Apple ProRes 422", "prores", false),
                   c("DNxHR_LB", "DNxHR LB", "dnx", false)]
        return [
            RenderFormatOption(id: "mov", label: "QuickTime", fileExtension: ".mov", codecs: mov),
            RenderFormatOption(id: "mp4", label: "MP4", fileExtension: ".mp4", codecs: Array(mov.prefix(2))),
            RenderFormatOption(id: "mxf_op1a", label: "MXF OP1A", fileExtension: ".mxf",
                               codecs: [c("DNxHR_LB", "DNxHR LB", "dnx", false)]),
        ]
    }

    static func baseState() -> AppState {
        let state = AppState(previewMode: true)
        state.renderOptions = renderOptions()
        state.outputProfiles = profiles()
        state.selectedProfileID = "builtin.prores-proxy-1080p"
        state.resolveVersion = "21.2.0.0012"
        state.resolveConnected = true
        state.recentFolders = [
            root,
            "/Users/josh/Footage/RS_2609_Halcyon_Interview",
            "/Volumes/LUCID/Projects/RS_2604_Summit_Keynote",
            "/Volumes/CARD_A001",
        ]
        return state
    }

    static func idleState() -> AppState {
        let state = baseState()
        state.step = .idle
        return state
    }

    static func readyState() -> AppState {
        let state = baseState()
        let cards = sampleCards()
        state.selectedFolder = URL(fileURLWithPath: root)
        state.cards = decode([CardInfo].self, cards)
        state.selectedCardSources = Set(state.cards.filter { $0.cardId != "B001" }.map(\.assignmentKey))
        state.preflightResult = decode(PreflightResult.self, preflight(cards: cards))
        state.skippedInCameraProxies = [InCameraProxyFolder(folder: "\(root)/20261118/Videos/FX6/B006/SUB", count: 9, reason: "sony-sub")]
        state.resolveSynced = true
        state.step = .ready
        return state
    }

    static func renderingState() -> AppState {
        let state = readyState()
        state.step = .rendering
        state.renderProgress = 46
        state.renderMessage = "Rendering A998 (Venice2) — clip 9 of 12"
        state.renderEtaSeconds = 412
        state.renderJobs = [
            JobProgress(id: "1", name: "Venice2_A999", status: "complete", pct: 100, timeTakenSeconds: 148, renderFps: nil),
            JobProgress(id: "2", name: "Venice2_A998", status: "rendering", pct: 63, timeTakenSeconds: nil, renderFps: 71.4),
            JobProgress(id: "3", name: "FX6_B006", status: "queued", pct: 0, timeTakenSeconds: nil, renderFps: nil),
            JobProgress(id: "4", name: "Z7II_C002", status: "queued", pct: 0, timeTakenSeconds: nil, renderFps: nil),
            JobProgress(id: "5", name: "Unidentified_Phone_BRoll", status: "queued", pct: 0, timeTakenSeconds: nil, renderFps: nil),
        ]
        return state
    }

    static func resultsState() -> AppState {
        let state = readyState()
        let day = "\(root)/20261118/Videos"
        state.renderResult = decode(RenderResult.self, [
            "results": [
                ["timeline_name": "Venice2_A999", "card_id": "A999", "camera_label": "Venice2",
                 "output_dir": "\(day)/Venice2_Proxy", "source_clip_count": 7, "output_clip_count": 7, "success": true],
                ["timeline_name": "Venice2_A998", "card_id": "A998", "camera_label": "Venice2",
                 "output_dir": "\(day)/Venice2_Proxy", "source_clip_count": 7, "output_clip_count": 7, "success": true],
                ["timeline_name": "FX6_B006", "card_id": "B006", "camera_label": "FX6",
                 "output_dir": "\(day)/FX6_Proxy", "source_clip_count": 9, "output_clip_count": 9, "success": true],
                ["timeline_name": "Z7II_C002", "card_id": "C002", "camera_label": "Z7II",
                 "output_dir": "\(day)/Z7II_Proxy", "source_clip_count": 6, "output_clip_count": 6, "success": true,
                 "warnings": ["Resolve ignored the 24-bit audio setting; proxies use its default bit depth."]],
                ["timeline_name": "Unidentified_Phone_BRoll", "card_id": "Phone_BRoll", "camera_label": "Unidentified",
                 "output_dir": "\(root)/20261118/Misc/Phone_BRoll_Proxy", "source_clip_count": 4, "output_clip_count": 4, "success": true],
            ],
            "total_rendered": 33, "total_failed": 0,
            "profile_name": "ProRes 422 Proxy (1080p)",
            "profile_summary": "QuickTime · Apple ProRes 422 Proxy · fit 1080p · PCM 24-bit 48 kHz · <clip>_Proxy",
            "clips_already_done": 5, "unusable_removed": 0, "cancelled": false,
        ] as [String: Any])
        state.step = .renderComplete
        return state
    }

    /// Cancelled partway through A998: A999 finished, A998 got 3 of 7,
    /// the rest never started (33 planned → 10 finished, 23 not rendered).
    static func resultsCancelledState() -> AppState {
        let state = readyState()
        let day = "\(root)/20261118/Videos"
        state.renderResult = decode(RenderResult.self, [
            "results": [
                ["timeline_name": "Venice2_A999", "card_id": "A999", "camera_label": "Venice2",
                 "output_dir": "\(day)/Venice2_Proxy", "source_clip_count": 7, "output_clip_count": 7, "success": true],
                ["timeline_name": "Venice2_A998", "card_id": "A998", "camera_label": "Venice2",
                 "output_dir": "\(day)/Venice2_Proxy", "source_clip_count": 7, "output_clip_count": 3, "success": false,
                 "error": "Render stopped",
                 "failed_clips": ["A998C009.mxf: not rendered", "A998C010.mxf: not rendered",
                                  "A998C011.mxf: not rendered", "A998C012.mxf: not rendered"]],
            ],
            "total_rendered": 10, "total_failed": 4,
            "profile_name": "ProRes 422 Proxy (1080p)",
            "profile_summary": "QuickTime · Apple ProRes 422 Proxy · fit 1080p · PCM 24-bit 48 kHz · <clip>_Proxy",
            "clips_already_done": 5, "unusable_removed": 0, "cancelled": true,
        ] as [String: Any])
        state.userRequestedCancel = true
        state.step = .renderComplete
        return state
    }

    static func reorganizeState() -> AppState {
        let state = readyState()
        state.selectedFolder = URL(fileURLWithPath: "/Volumes/SHUTTLE_02/Northwind_Offload")
        let src = "/Volumes/SHUTTLE_02/Northwind_Offload"
        func move(_ source: String, _ dest: String, _ type: String, _ model: String, _ reel: String, _ files: Int) -> [String: Any] {
            ["source": "\(src)/\(source)", "destination": "\(root)/20261118/\(dest)", "media_type": type,
             "camera_model": model, "reel": reel, "date": "20261118", "file_count": files]
        }
        state.reorgFolderTemplate = ReorgFolderTemplate.standard.rawValue
        state.reorgJobName = "RS_2611_Northwind_Launch"
        state.reorgPlan = decode(ReorgPlanResult.self, [
            "job_name": "RS_2611_Northwind_Launch", "root_path": root, "folder_template": "standard",
            "moves": [
                move("A_Venice/A999", "Videos/Venice2/A999", "video", "Venice2", "A999", 7),
                move("A_Venice/A998", "Videos/Venice2/A998", "video", "Venice2", "A998", 12),
                move("B_FX6/B001", "Videos/FX6/B001", "video", "FX6", "B001", 18),
                move("B_FX6/B006", "Videos/FX6/B006", "video", "FX6", "B006", 9),
                move("C_Z7/C002", "Videos/Z7II/C002", "video", "Z7II", "C002", 6),
                move("Sound/833_Day1", "Audio/833/833_Day1", "audio", "833", "833_Day1", 64),
                move("Stills/DCIM", "Photos/Z7II/DCIM", "photo", "Z7II", "DCIM", 212),
            ],
            "warnings": [],
            "conflicts": [],
            "needs_review": [[
                "card_id": "Phone_BRoll", "camera_type": "Unknown", "source": "\(src)/Misc/Phone_BRoll",
                "suggested_label": "iPhone", "review_reason": "unidentified-camera",
                "candidates": [["camera_type": "Apple", "camera_label": "iPhone"]], "clip_count": 4,
            ]],
            "blocked": [],
        ] as [String: Any])
        return state
    }

    static var inspectedCardSource: String { "\(root)/20261118/Videos/Venice2/A999" }

    static func inspectorState() -> AppState {
        let state = readyState()
        state.cameraAssignments[inspectedCardSource] = "Venice2_A"
        return state
    }

    static func reorganizeClockResetState() -> AppState {
        let state = readyState()
        let src = "/Volumes/SHUTTLE_02/Northwind_Offload"
        state.selectedFolder = URL(fileURLWithPath: src)
        func move(_ source: String, _ dest: String, _ date: String, _ type: String, _ model: String,
                  _ reel: String, _ files: Int) -> [String: Any] {
            ["source": "\(src)/\(source)", "destination": "\(root)/\(date)/\(dest)", "media_type": type,
             "camera_model": model, "reel": reel, "date": date, "file_count": files]
        }
        func warning(_ card: String) -> [String: Any] {
            ["source": "\(src)/20261028/A_Venice/\(card)", "card_id": card, "camera_label": "Venice2",
             "detected_date": "20220101", "suggested_date": "20261028",
             "reason": "Clip dates (2022-01-01) are 1031 days from the folder date (2026-10-28); the camera clock may have been reset."]
        }
        state.reorgFolderTemplate = ReorgFolderTemplate.standard.rawValue
        state.reorgJobName = "RS_2611_Northwind_Launch"
        state.reorgPlan = decode(ReorgPlanResult.self, [
            "job_name": "RS_2611_Northwind_Launch", "root_path": root, "folder_template": "standard",
            "moves": [
                move("20261028/A_Venice/A001", "Videos/Venice2/A001", "20220101", "video", "Venice2", "A001", 14),
                move("20261028/A_Venice/A002", "Videos/Venice2/A002", "20220101", "video", "Venice2", "A002", 9),
                move("20261028/B_FX6/B003", "Videos/FX6/B003", "20261028", "video", "FX6", "B003", 21),
                move("20261028/Sound/833_D2", "Audio/833/833_D2", "20261028", "audio", "833", "833_D2", 48),
            ],
            "warnings": [],
            "conflicts": [],
            "needs_review": [],
            "blocked": [],
            "date_warnings": [warning("A001"), warning("A002")],
            "already_organized_count": 2,
        ] as [String: Any])
        return state
    }
}
