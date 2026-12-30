// Regenerates frame.png and blank.png, the still frames the desktop tests feed to the helper:
//     xcrun swiftc -O -o /tmp/make_frame make_frame.swift && /tmp/make_frame .
// frame.png is 800x300 pixels (a 400x150 point window at scale 2) with two lines of text.

import AppKit

func render(_ lines: [(String, CGFloat)], to url: URL) {
    let width = 800, height = 300
    let space = CGColorSpaceCreateDeviceRGB()
    let context = CGContext(
        data: nil, width: width, height: height, bitsPerComponent: 8, bytesPerRow: 0, space: space,
        bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
    context.setFillColor(CGColor(red: 1, green: 1, blue: 1, alpha: 1))
    context.fill(CGRect(x: 0, y: 0, width: width, height: height))
    NSGraphicsContext.current = NSGraphicsContext(cgContext: context, flipped: false)
    for (text, baseline) in lines {
        let attributes: [NSAttributedString.Key: Any] = [
            .font: NSFont.systemFont(ofSize: 44), .foregroundColor: NSColor.black,
        ]
        NSAttributedString(string: text, attributes: attributes).draw(at: CGPoint(x: 40, y: baseline))
    }
    let destination = CGImageDestinationCreateWithURL(url as CFURL, "public.png" as CFString, 1, nil)!
    CGImageDestinationAddImage(destination, context.makeImage()!, nil)
    CGImageDestinationFinalize(destination)
}

let folder = URL(fileURLWithPath: CommandLine.arguments[1])
render([("Quarterly report ready", 190), ("Invoice total 4821", 70)], to: folder.appendingPathComponent("frame.png"))
render([], to: folder.appendingPathComponent("blank.png"))
