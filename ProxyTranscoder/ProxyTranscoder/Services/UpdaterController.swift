import Foundation
import Observation
import Sparkle

/// Wraps Sparkle's `SPUStandardUpdaterController` for SwiftUI menu items and
/// Settings controls, while keeping background update checks out of the way of
/// active renders or reorganizations.
@MainActor
@Observable
final class UpdaterController: NSObject, SPUUpdaterDelegate {
    private var controller: SPUStandardUpdaterController?
    @ObservationIgnored private var canCheckObservation: NSKeyValueObservation?
    @ObservationIgnored private var lastCheckObservation: NSKeyValueObservation?

    private(set) var canCheckForUpdates = false
    private(set) var lastUpdateCheckDate: Date?

    /// Reflects `SPUUpdater.automaticallyChecksForUpdates` for SwiftUI bindings.
    var automaticallyChecksForUpdates: Bool {
        didSet {
            guard let updater = controller?.updater,
                  updater.automaticallyChecksForUpdates != automaticallyChecksForUpdates else { return }
            updater.automaticallyChecksForUpdates = automaticallyChecksForUpdates
        }
    }

    /// Reflects `SPUUpdater.automaticallyDownloadsUpdates` for SwiftUI bindings.
    var automaticallyDownloadsUpdates: Bool {
        didSet {
            guard let updater = controller?.updater,
                  updater.automaticallyDownloadsUpdates != automaticallyDownloadsUpdates else { return }
            updater.automaticallyDownloadsUpdates = automaticallyDownloadsUpdates
        }
    }

    /// Return `true` while a render or reorganization is running so scheduled
    /// background checks don't interrupt active work.
    @ObservationIgnored var isBusy: (() -> Bool)?

    /// Called right before Sparkle terminates and relaunches the app.
    @ObservationIgnored var onWillRelaunch: (() -> Void)?

    var isAvailable: Bool { controller != nil }

    init(disabled: Bool = false) {
        self.automaticallyChecksForUpdates = true
        self.automaticallyDownloadsUpdates = false
        super.init()

        guard !disabled else { return }

        let standardController = SPUStandardUpdaterController(
            startingUpdater: true,
            updaterDelegate: self,
            userDriverDelegate: nil
        )
        self.controller = standardController

        let updater = standardController.updater
        self.canCheckForUpdates = updater.canCheckForUpdates
        self.lastUpdateCheckDate = updater.lastUpdateCheckDate
        self.automaticallyChecksForUpdates = updater.automaticallyChecksForUpdates
        self.automaticallyDownloadsUpdates = updater.automaticallyDownloadsUpdates

        canCheckObservation = updater.observe(\.canCheckForUpdates, options: [.new]) { [weak self] updater, _ in
            let value = updater.canCheckForUpdates
            Task { @MainActor [weak self] in
                self?.canCheckForUpdates = value
            }
        }

        lastCheckObservation = updater.observe(\.lastUpdateCheckDate, options: [.new]) { [weak self] updater, _ in
            let value = updater.lastUpdateCheckDate
            Task { @MainActor [weak self] in
                self?.lastUpdateCheckDate = value
            }
        }
    }

    func checkForUpdates() {
        controller?.checkForUpdates(nil)
    }

    var versionDisplayString: String {
        let short = Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "—"
        let build = Bundle.main.object(forInfoDictionaryKey: "CFBundleVersion") as? String ?? "—"
        return "Version \(short) (\(build))"
    }

    // MARK: - SPUUpdaterDelegate

    func updater(_ updater: SPUUpdater, mayPerform updateCheck: SPUUpdateCheck) throws {
        if updateCheck == .updatesInBackground, isBusy?() == true {
            throw NSError(
                domain: Bundle.main.bundleIdentifier ?? "com.emotionstudios.ProxyTranscoder",
                code: 1,
                userInfo: [
                    NSLocalizedDescriptionKey: "Background update checks are paused while a render or reorganization is in progress."
                ]
            )
        }
    }

    func updaterWillRelaunchApplication(_ updater: SPUUpdater) {
        onWillRelaunch?()
    }
}
