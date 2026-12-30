// One still frame per process, on request (B19). This file is the only place that touches
// ScreenCaptureKit: there is no stream, no timer and no retained session, and the process exits
// as soon as the frame is written.

import CoreGraphics
import Foundation
import ImageIO
import ScreenCaptureKit
import UniformTypeIdentifiers
import Vision

let userDeclinedCapture = -3801

/// Carries framework objects out of a callback; they are only read afterwards.
struct Carried<Value>: @unchecked Sendable {
    let value: Value
}

@MainActor
func shareableContent() async throws -> SCShareableContent {
    let carried: Carried<SCShareableContent> = try await withCheckedThrowingContinuation {
        continuation in
        SCShareableContent.getExcludingDesktopWindows(false, onScreenWindowsOnly: true) {
            content, error in
            if let content {
                continuation.resume(returning: Carried(value: content))
            } else {
                continuation.resume(throwing: captureError(error))
            }
        }
    }
    return carried.value
}

func captureError(_ error: (any Error)?) -> HelperError {
    guard let error = error as NSError? else {
        return HelperError(code: "CAPTURE_FAILED", message: "the screen could not be captured")
    }
    if error.code == userDeclinedCapture {
        return permissionError("screen_recording")
    }
    return HelperError(
        code: "CAPTURE_FAILED", message: "the screen could not be captured",
        details: ["reason": "\(error.domain) \(error.code)"])
}

/// Window numbers of one process, front to back.
func stackingOrder(pid: Int32) -> [UInt32] {
    let options: CGWindowListOption = [.optionOnScreenOnly, .excludeDesktopElements]
    guard let list = CGWindowListCopyWindowInfo(options, kCGNullWindowID) as? [[String: Any]] else {
        return []
    }
    return list.filter { ($0[kCGWindowOwnerPID as String] as? NSNumber)?.int32Value == pid }
        .compactMap { ($0[kCGWindowNumber as String] as? NSNumber)?.uint32Value }
}

@MainActor
func chooseWindow(_ content: SCShareableContent, app: AppRecord, title: String?) throws -> SCWindow {
    var candidates = content.windows.filter {
        $0.owningApplication?.processID == app.pid && $0.windowLayer == 0 && $0.isOnScreen
            && $0.frame.width > 1 && $0.frame.height > 1
    }
    if let title {
        candidates = candidates.filter { $0.title == title }
        guard candidates.count <= 1 else {
            throw HelperError(
                code: "AMBIGUOUS_WINDOW", message: "more than one window has that title")
        }
    }
    let order = stackingOrder(pid: app.pid)
    let front = candidates.min {
        (order.firstIndex(of: $0.windowID) ?? Int.max) < (order.firstIndex(of: $1.windowID) ?? Int.max)
    }
    guard let window = front else {
        throw HelperError(code: "WINDOW_NOT_FOUND", message: "the application shows no such window")
    }
    return window
}

@MainActor
func captureFrame(_ target: CaptureTarget, exclude: Set<String>, maxDimension: Int) async throws
    -> Frame
{
    // Asking ScreenCaptureKit without access makes macOS prompt, so the check comes first.
    guard CGPreflightScreenCaptureAccess() else {
        throw permissionError("screen_recording")
    }
    let content = try await shareableContent()
    let filter: SCContentFilter
    var source: [String: Any]
    var excluded: [String] = []
    switch target {
    case .window(let app, let title):
        let window = try chooseWindow(content, app: app, title: title)
        filter = SCContentFilter(desktopIndependentWindow: window)
        source = [
            "kind": "window", "window_id": Int(window.windowID), "title": window.title ?? "",
            "bundle_id": app.bundleID, "pid": Int(app.pid), "frame": rectangle(window.frame),
        ]
    case .display(let id):
        let wanted = id ?? CGMainDisplayID()
        guard let display = content.displays.first(where: { $0.displayID == wanted }) else {
            throw HelperError(code: "DISPLAY_NOT_FOUND", message: "no such display")
        }
        let hidden = content.applications.filter { listed($0.bundleIdentifier, exclude) }
        excluded = hidden.map { $0.bundleIdentifier }.sorted()
        filter = SCContentFilter(display: display, excludingApplications: hidden, exceptingWindows: [])
        source = ["kind": "display", "display_id": Int(display.displayID), "frame": rectangle(display.frame)]
    }
    var scale = Double(filter.pointPixelScale)
    var width = Int((filter.contentRect.width * scale).rounded())
    var height = Int((filter.contentRect.height * scale).rounded())
    guard width > 0, height > 0 else {
        throw HelperError(code: "CAPTURE_FAILED", message: "the target has no visible area")
    }
    let longest = max(width, height)
    if longest > maxDimension {
        let ratio = Double(maxDimension) / Double(longest)
        width = max(1, Int(Double(width) * ratio))
        height = max(1, Int(Double(height) * ratio))
        scale *= ratio
    }
    let configuration = SCStreamConfiguration()
    configuration.width = width
    configuration.height = height
    configuration.showsCursor = false
    configuration.ignoreShadowsSingleWindow = true
    configuration.captureResolution = .best
    let carried: Carried<CGImage> = try await withCheckedThrowingContinuation { continuation in
        SCScreenshotManager.captureImage(contentFilter: filter, configuration: configuration) {
            image, error in
            if let image {
                continuation.resume(returning: Carried(value: image))
            } else {
                continuation.resume(throwing: captureError(error))
            }
        }
    }
    source["frame_points"] = rectangle(filter.contentRect)
    return Frame(
        width: carried.value.width, height: carried.value.height, scale: scale,
        capturedAt: Date(), source: source, excluded: excluded, image: carried.value)
}

func writePNG(_ image: CGImage, to url: URL) throws {
    let type = UTType.png.identifier as CFString
    guard let destination = CGImageDestinationCreateWithURL(url as CFURL, type, 1, nil) else {
        throw HelperError(code: "CAPTURE_FAILED", message: "cannot create the image file")
    }
    CGImageDestinationAddImage(destination, image, nil)
    guard CGImageDestinationFinalize(destination) else {
        throw HelperError(code: "CAPTURE_FAILED", message: "cannot write the image file")
    }
}

func readImage(_ url: URL) throws -> CGImage {
    guard let source = CGImageSourceCreateWithURL(url as CFURL, nil),
        let image = CGImageSourceCreateImageAtIndex(source, 0, nil)
    else {
        throw HelperError(code: "IMAGE_UNREADABLE", message: "the file is not a readable image")
    }
    return image
}

/// Recognised lines with boxes as fractions of the image, origin at the top left.
func recognizeText(_ image: CGImage, languages: [String]) throws -> [String: Any] {
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.usesLanguageCorrection = true
    if languages.isEmpty {
        request.automaticallyDetectsLanguage = true
    } else {
        request.recognitionLanguages = languages
    }
    do {
        try VNImageRequestHandler(cgImage: image, options: [:]).perform([request])
    } catch {
        throw HelperError(
            code: "OCR_FAILED", message: "text recognition failed",
            details: ["reason": error.localizedDescription])
    }
    var blocks: [[String: Any]] = []
    for observation in request.results ?? [] {
        guard let best = observation.topCandidates(1).first else { continue }
        let box = observation.boundingBox
        let top = 1 - box.origin.y - box.size.height
        blocks.append([
            "text": best.string,
            "confidence": (Double(best.confidence) * 1000).rounded() / 1000,
            "box": [box.origin.x, top, box.size.width, box.size.height].map {
                (Double($0) * 10000).rounded() / 10000
            },
        ])
    }
    blocks.sort { first, second in
        let a = first["box"] as? [Double] ?? [], b = second["box"] as? [Double] ?? []
        guard a.count == 4, b.count == 4 else { return false }
        return abs(a[1] - b[1]) > 0.01 ? a[1] < b[1] : a[0] < b[0]
    }
    return [
        "engine": "Vision VNRecognizeTextRequest", "revision": request.revision,
        "width": image.width, "height": image.height, "blocks": blocks,
    ]
}
