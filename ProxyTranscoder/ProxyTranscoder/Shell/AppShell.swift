import SwiftUI

struct AppShell<Content: View>: View {
    @Environment(AppState.self) private var appState
    @ViewBuilder let content: () -> Content

    var body: some View {
        content()
            .frame(maxWidth: .infinity, maxHeight: .infinity)
            .toolbar {
                ToolbarItem(placement: .principal) {
                    WorkflowBreadcrumb()
                }
                ToolbarItem(placement: .primaryAction) {
                    ResolveStatusBadge()
                }
            }
    }
}
