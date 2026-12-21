// swift-tools-version: 5.9
// AI Usage quick panel: the dashboard in a PanelKit SearchPanel, toggled by a global shortcut or the menu bar.
import PackageDescription

let package = Package(
    name: "AIUsagePanel",
    platforms: [.macOS(.v13)],
    dependencies: [
        // PanelKit is pinned by exact version, as its README asks of consumers.
        .package(url: "https://github.com/beamshyft/panel-kit", exact: "1.0.0"),
    ],
    targets: [
        .executableTarget(
            name: "AIUsagePanel",
            dependencies: [
                .product(name: "PanelKit", package: "panel-kit"),
                .product(name: "PanelKitMac", package: "panel-kit"),
            ]
        ),
    ]
)
