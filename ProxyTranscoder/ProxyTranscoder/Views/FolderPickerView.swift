import SwiftUI
import AppKit

struct FolderPickerView: View {
    @Environment(AppState.self) private var appState
    @State private var selectedURL: URL?
    @State private var isDragOver = false

    var body: some View {
        VStack(spacing: 32) {
            Spacer()

            Image(systemName: "film.stack")
                .font(.system(size: 64))
                .foregroundStyle(.secondary)

            VStack(spacing: 8) {
                Text("Proxy Transcoder")
                    .font(.largeTitle)
                    .fontWeight(.bold)

                Text("Select a folder containing camera cards to scan")
                    .font(.title3)
                    .foregroundStyle(.secondary)
            }

            // Drop zone
            RoundedRectangle(cornerRadius: 12)
                .strokeBorder(
                    isDragOver ? Color.accentColor : Color.secondary.opacity(0.3),
                    style: StrokeStyle(lineWidth: 2, dash: [8, 4])
                )
                .frame(maxWidth: 500, maxHeight: 120)
                .overlay {
                    VStack(spacing: 8) {
                        if let url = selectedURL {
                            Label(url.lastPathComponent, systemImage: "folder.fill")
                                .font(.headline)
                            Text(url.path)
                                .font(.caption)
                                .foregroundStyle(.secondary)
                                .lineLimit(1)
                                .truncationMode(.head)
                        } else {
                            Label("Drop a folder here", systemImage: "arrow.down.doc")
                                .foregroundStyle(.secondary)
                        }
                    }
                }
                .onDrop(of: [.fileURL], isTargeted: $isDragOver) { providers in
                    guard let provider = providers.first else { return false }
                    _ = provider.loadObject(ofClass: URL.self) { url, _ in
                        guard let url, url.hasDirectoryPath else { return }
                        DispatchQueue.main.async {
                            selectedURL = url
                        }
                    }
                    return true
                }

            HStack(spacing: 16) {
                Button("Choose Folder...") {
                    chooseFolder()
                }
                .buttonStyle(.bordered)

                Button("Scan") {
                    guard let url = selectedURL else { return }
                    Task {
                        await appState.scan(folder: url)
                    }
                }
                .buttonStyle(.borderedProminent)
                .disabled(selectedURL == nil)
            }

            Spacer()
        }
        .padding(40)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }

    private func chooseFolder() {
        let panel = NSOpenPanel()
        panel.title = "Select Camera Card Folder"
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.allowsMultipleSelection = false
        panel.canCreateDirectories = false

        if panel.runModal() == .OK, let url = panel.url {
            selectedURL = url
        }
    }
}
