import AppKit
import SwiftUI

enum HostAppearance {
    static let accent = Color(red: 57 / 255, green: 210 / 255, blue: 247 / 255)
    static let cardRadius: CGFloat = 20
    static let toolbarControlHeight: CGFloat = 32

    @MainActor
    static func configureWindow(_ window: NSWindow) {
        window.title = "原神串流主机"
        window.titleVisibility = .hidden
        window.titlebarAppearsTransparent = true
        window.titlebarSeparatorStyle = .none
        window.styleMask.insert(.fullSizeContentView)
        window.toolbarStyle = .unifiedCompact
        window.backgroundColor = .clear
        window.isOpaque = false
        window.minSize = NSSize(width: 740, height: 620)
    }
}

/// The system material follows window activation, appearance and Reduce Transparency.
struct HostFrostedBackground: NSViewRepresentable {
    func makeNSView(context: Context) -> NSVisualEffectView {
        let view = NSVisualEffectView()
        view.material = .underWindowBackground
        view.blendingMode = .behindWindow
        view.state = .followsWindowActiveState
        return view
    }

    func updateNSView(_ view: NSVisualEffectView, context: Context) {}
}

private struct HostCardModifier: ViewModifier {
    func body(content: Content) -> some View {
        content
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(.regularMaterial, in: RoundedRectangle(cornerRadius: HostAppearance.cardRadius, style: .continuous))
            .overlay {
                RoundedRectangle(cornerRadius: HostAppearance.cardRadius, style: .continuous)
                    .strokeBorder(.primary.opacity(0.055), lineWidth: 0.5)
                    .allowsHitTesting(false)
            }
    }
}

private struct HostActionButtonStyle: ButtonStyle {
    @Environment(\.isEnabled) private var isEnabled
    let prominent: Bool

    @ViewBuilder
    func makeBody(configuration: Configuration) -> some View {
        if #available(macOS 26.0, *) {
            label(configuration)
                .glassEffect(.regular.tint(prominent ? HostAppearance.accent : nil).interactive(), in: Capsule())
                .opacity(isEnabled ? 1 : 0.45)
        } else if prominent {
            label(configuration)
                .background(HostAppearance.accent, in: Capsule())
                .opacity(isEnabled ? 1 : 0.45)
        } else {
            label(configuration)
                .background(.regularMaterial, in: Capsule())
                .opacity(isEnabled ? 1 : 0.45)
        }
    }

    private func label(_ configuration: Configuration) -> some View {
        configuration.label
            .font(.system(size: 12, weight: .medium))
            .foregroundStyle(prominent ? Color.black : Color.primary)
            .lineLimit(1)
            .opacity(configuration.isPressed ? 0.7 : 1)
            .padding(.horizontal, 12)
            .frame(height: HostAppearance.toolbarControlHeight)
            .contentShape(Capsule())
    }
}

private struct HostGlassBadgeModifier: ViewModifier {
    @ViewBuilder
    func body(content: Content) -> some View {
        if #available(macOS 26.0, *) {
            content.glassEffect(.regular, in: Capsule())
        } else {
            content.background(.regularMaterial, in: Capsule())
        }
    }
}

private struct HostToolbarIconButtonStyle: ButtonStyle {
    @Environment(\.isEnabled) private var isEnabled

    @ViewBuilder
    func makeBody(configuration: Configuration) -> some View {
        if #available(macOS 26.0, *) {
            label(configuration)
                .glassEffect(.regular.interactive(), in: Circle())
                .opacity(isEnabled ? 1 : 0.45)
        } else {
            label(configuration)
                .background(.regularMaterial, in: Circle())
                .opacity(isEnabled ? 1 : 0.45)
        }
    }

    private func label(_ configuration: Configuration) -> some View {
        configuration.label
            .opacity(configuration.isPressed ? 0.7 : 1)
            .frame(width: HostAppearance.toolbarControlHeight, height: HostAppearance.toolbarControlHeight)
            .contentShape(Circle())
    }
}

extension View {
    func hostCard() -> some View { modifier(HostCardModifier()) }
    func hostButtonStyle(prominent: Bool = false) -> some View {
        buttonStyle(HostActionButtonStyle(prominent: prominent))
    }
    func hostGlassBadge() -> some View { modifier(HostGlassBadgeModifier()) }
    func hostToolbarButtonStyle() -> some View { buttonStyle(HostToolbarIconButtonStyle()) }
}
