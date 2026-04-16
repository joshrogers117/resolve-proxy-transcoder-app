import SwiftUI

struct Chip: View {
    enum Tone {
        case neutral, accent, success, warning, danger

        var foreground: Color {
            switch self {
            case .neutral: return .secondary
            case .accent: return .accentColor
            case .success: return .green
            case .warning: return .orange
            case .danger: return .red
            }
        }

        var background: some ShapeStyle {
            switch self {
            case .neutral: return AnyShapeStyle(.quaternary)
            case .accent: return AnyShapeStyle(Color.accentColor.opacity(0.15))
            case .success: return AnyShapeStyle(Color.green.opacity(0.15))
            case .warning: return AnyShapeStyle(Color.orange.opacity(0.15))
            case .danger: return AnyShapeStyle(Color.red.opacity(0.15))
            }
        }
    }

    let text: String
    var symbol: String? = nil
    var tone: Tone = .neutral
    var monospacedDigits: Bool = false

    var body: some View {
        HStack(spacing: 4) {
            if let symbol {
                Image(systemName: symbol)
            }
            Text(text)
                .modifier(MonospacedDigitsIf(enabled: monospacedDigits))
        }
        .font(.caption)
        .foregroundStyle(tone.foreground)
        .padding(.horizontal, Spacing.sm)
        .padding(.vertical, 3)
        .background(tone.background, in: Capsule())
    }
}

private struct MonospacedDigitsIf: ViewModifier {
    let enabled: Bool
    func body(content: Content) -> some View {
        if enabled {
            content.monospacedDigit()
        } else {
            content
        }
    }
}
