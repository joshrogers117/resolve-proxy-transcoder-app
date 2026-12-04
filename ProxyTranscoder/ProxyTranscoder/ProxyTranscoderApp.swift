import SwiftUI
import AppKit

/// Quit handling: confirm before stopping a render / reorganize, and always
/// stop the Python bridge cleanly (SIGTERM → it finishes the current folder
/// move and flushes the reorganize log) on the way out.
final class AppDelegate: NSObject, NSApplicationDelegate {
    weak var appState: AppState?

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        guard let appState, appState.step == .rendering || appState.step == .reorganizing else {
            return .terminateNow
        }
        let isRender = appState.step == .rendering
        let alert = NSAlert()
        alert.alertStyle = .warning
        alert.messageText = isRender ? "A render is in progress" : "A reorganization is in progress"
        alert.informativeText = isRender
            ? "Quitting now will stop the render and may leave unfinished proxy files. Unfinished proxies are replaced the next time you render."
            : "Quitting now will stop the reorganization after the folder currently being moved. You can undo or finish it later from the reorganize log."
        alert.addButton(withTitle: "Keep Running")   // default (Return)
        let stop = alert.addButton(withTitle: "Stop & Quit")
        stop.hasDestructiveAction = true
        guard alert.runModal() == .alertSecondButtonReturn else { return .terminateCancel }
        appState.requestStopForQuit()
        // Wait for the bridge off the main thread (no beachball), then let
        // AppKit finish quitting.
        let bridge = appState.bridge
        DispatchQueue.global(qos: .userInitiated).async {
            // Give the cancel a moment to reach the bridge before SIGTERM.
            usleep(300_000)
            bridge.stop(timeout: 8)
            Task { @MainActor in
                NSApp.reply(toApplicationShouldTerminate: true)
            }
        }
        return .terminateLater
    }

    func applicationWillTerminate(_ notification: Notification) {
        appState?.bridge.stop()
    }
}

@main
struct ProxyTranscoderApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) private var appDelegate
    @State private var appState: AppState
    @State private var updater: UpdaterController

    init() {
        let snapshotDir = SnapshotRunner.requestedDirectory
        let isSnapshot = snapshotDir != nil
        // Snapshot mode never starts the Python bridge, Resolve monitor, or Sparkle updater.
        let state = AppState(previewMode: isSnapshot)
        let updaterController = UpdaterController(disabled: isSnapshot)
        updaterController.isBusy = { [weak state] in
            guard let state else { return false }
            return state.step == .rendering || state.step == .reorganizing
        }
        updaterController.onWillRelaunch = { [weak state] in
            state?.bridge.stop()
        }
        _appState = State(initialValue: state)
        _updater = State(initialValue: updaterController)
        if let snapshotDir {
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.3) {
                MainActor.assumeIsolated {
                    SnapshotRunner.renderAll(to: snapshotDir)
                    NSApp.terminate(nil)
                }
            }
        }
    }

    var body: some Scene {
        WindowGroup {
            ContentView()
                .environment(appState)
                .frame(minWidth: 520, idealWidth: 580, minHeight: 620, idealHeight: 740)
                .onAppear { appDelegate.appState = appState }
        }
        .defaultSize(width: 580, height: 740)
        .windowResizability(.contentMinSize)
        .windowStyle(.titleBar)
        .windowToolbarStyle(.unified(showsTitle: false))
        .commands {
            CommandGroup(after: .appInfo) {
                Button("Check for Updates…") {
                    updater.checkForUpdates()
                }
                .disabled(!updater.canCheckForUpdates)
            }
            CommandGroup(replacing: .newItem) {
                Button("Open Folder…") {
                    appState.chooseFolderAndScan()
                }
                .keyboardShortcut("o", modifiers: .command)
                .disabled(!appState.canChangeFolder)
            }
            CommandGroup(after: .appSettings) {
                Button("Output Profiles…") {
                    appState.showProfilesEditor = true
                }
                .keyboardShortcut(",", modifiers: [.command, .option])
                .disabled(!appState.canOpenProfilesEditor)
            }
            CommandGroup(after: .help) {
                Divider()
                Button("Open Bridge Log…") {
                    Task { await appState.openBridgeLog() }
                }
            }
        }
        Settings {
            ProductionSettings()
                .environment(appState)
                .environment(updater)
        }
    }
}

private struct ProductionSettings: View {
    @Environment(AppState.self) private var appState
    @Environment(UpdaterController.self) private var updater

    var body: some View {
        @Bindable var updater = updater

        Form {
            Section("Updates") {
                HStack {
                    VStack(alignment: .leading, spacing: 2) {
                        Text(updater.versionDisplayString)
                            .font(.body)
                        if let lastCheck = updater.lastUpdateCheckDate {
                            Text("Last checked \(lastCheck.formatted(date: .abbreviated, time: .shortened))")
                                .font(.caption)
                                .foregroundStyle(.secondary)
                        }
                    }
                    Spacer()
                    Button("Check for Updates…") {
                        updater.checkForUpdates()
                    }
                    .disabled(!updater.canCheckForUpdates)
                }

                Toggle("Automatically check for updates", isOn: $updater.automaticallyChecksForUpdates)
                    .disabled(!updater.isAvailable)

                Toggle("Automatically download updates", isOn: $updater.automaticallyDownloadsUpdates)
                    .disabled(!updater.isAvailable || !updater.automaticallyChecksForUpdates)
            }

            Section("Production") {
                Toggle("Emotion Studios Mode", isOn: Binding(
                    get: { appState.emotionStudiosMode },
                    set: { enabled in Task { await appState.setEmotionStudiosMode(enabled) } }
                ))
                .disabled(!appState.canChangeEmotionStudiosMode)
            }

            Section("Studio proxy settings") {
                LabeledContent("Format", value: "QuickTime H.265")
                LabeledContent("Frame size and audio channels", value: "Match source")
                LabeledContent("File naming", value: "Source name with .mov extension")
            }

            Section("Target bitrate by source height") {
                LabeledContent("Up to 1500 px", value: "4 Mbps")
                LabeledContent("1501–2500 px", value: "8 Mbps")
                LabeledContent("2501–3500 px", value: "10 Mbps")
                LabeledContent("3501 px and above", value: "16 Mbps")
            }
        }
        .formStyle(.grouped)
        .frame(width: 450, height: 560)
    }
}
