// swift-tools-version: 6.2
import PackageDescription

let package = Package(
    name: "FluidSubtitleWorker",
    platforms: [.macOS(.v15)],
    dependencies: [
        .package(
            url: "https://github.com/FluidInference/FluidAudio.git",
            revision: "c79c4106b954f81205113c3343e5a7e59a1089b5",
            traits: []
        )
    ],
    targets: [
        .executableTarget(
            name: "FluidSubtitleWorker",
            dependencies: [.product(name: "FluidAudio", package: "FluidAudio")]
        )
    ]
)
