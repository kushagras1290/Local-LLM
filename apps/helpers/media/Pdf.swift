// PDF text with page numbers through PDFKit. A page without a text layer is rendered and read
// with Vision, and says so. Scripts and actions in the file are never run.

import CoreGraphics
import Foundation
import PDFKit

let renderScale = 2.0

func render(_ page: PDFPage, maxPixels: Int) -> CGImage? {
    let bounds = page.bounds(for: .mediaBox)
    guard bounds.width > 0, bounds.height > 0 else { return nil }
    let area = Double(bounds.width * bounds.height)
    let scale = min(renderScale, (Double(maxPixels) / area).squareRoot())
    let width = Int(Double(bounds.width) * scale)
    let height = Int(Double(bounds.height) * scale)
    guard width > 0, height > 0,
        let context = CGContext(
            data: nil, width: width, height: height, bitsPerComponent: 8, bytesPerRow: 0,
            space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue)
    else { return nil }
    context.setFillColor(CGColor(red: 1, green: 1, blue: 1, alpha: 1))
    context.fill(CGRect(x: 0, y: 0, width: width, height: height))
    context.scaleBy(x: scale, y: scale)
    context.translateBy(x: -bounds.minX, y: -bounds.minY)
    page.draw(with: .mediaBox, to: context)
    return context.makeImage()
}

@MainActor
func readPdf(_ arguments: Arguments) throws -> [String: Any] {
    let maxPages = try arguments.integer("max-pages", default: 500, in: 1...100_000)
    let firstPage = try arguments.integer("first-page", default: 1, in: 1...100_000)
    let maxPixels = try arguments.integer("max-pixels", default: 16_000_000, in: 10_000...400_000_000)
    let recognise = arguments.text("ocr") != "off"
    let languages = (arguments.text("languages") ?? "").split(separator: ",").map(String.init)
    let writer = try LineWriter(path: arguments.text("out"))
    guard let document = PDFDocument(url: URL(fileURLWithPath: arguments.path)) else {
        throw Failure(code: "CORRUPT_DOCUMENT", message: "not a readable PDF")
    }
    if document.isLocked {
        throw Failure(code: "DOCUMENT_LOCKED", message: "the PDF needs a password")
    }
    if !document.allowsCopying && !document.allowsContentAccessibility {
        throw Failure(code: "DOCUMENT_RESTRICTED", message: "the PDF forbids text extraction")
    }
    let total = document.pageCount
    var read = 0
    var recognised = 0
    var empty: [Int] = []
    var stopped: String?
    let last = min(total, maxPages)
    for index in min(firstPage - 1, last)..<last {
        if tooHot() {
            stopped = "THERMAL"
            break
        }
        writer.write(["progress_page": index + 1])
        guard let page = document.page(at: index) else { continue }
        var text = (page.string ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        var method = "text"
        var line: [String: Any] = ["page": index + 1]
        if text.isEmpty, recognise, let image = render(page, maxPixels: maxPixels) {
            let lines = try recognizeText(in: image, languages: languages)
            text = lines.compactMap { $0["text"] as? String }.joined(separator: "\n")
            method = "ocr"
            if !lines.isEmpty {
                let scores = lines.compactMap { $0["confidence"] as? Double }
                line["confidence"] = scores.reduce(0, +) / Double(scores.count)
                recognised += 1
            }
        }
        read += 1
        if text.isEmpty {
            empty.append(index + 1)
            continue
        }
        line["text"] = text
        line["method"] = method
        writer.write(line)
    }
    var summary: [String: Any] = [
        "pages": total,
        "read": read,
        "ocr_pages": recognised,
        "empty_pages": empty,
        "covered": stopped == nil ? last : min(firstPage - 1, last) + read,
        "complete": stopped == nil && last >= total,
    ]
    if let stopped { summary["stopped"] = stopped }
    if let title = document.documentAttributes?[PDFDocumentAttribute.titleAttribute] as? String {
        summary["title"] = String(title.prefix(300))
    }
    return summary
}
