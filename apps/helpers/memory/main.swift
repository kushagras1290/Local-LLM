// suar-memory: sentence vectors from the NaturalLanguage model that ships with macOS.
//
//   suar-memory embed INPUT.json
//
// INPUT.json is a JSON array of strings. Writes one JSON document to stdout:
//   {"model": "...", "dimension": 512, "vectors": [[...], null, ...]}
// A text the model cannot embed gives null. Nothing is downloaded and nothing is written.
import Foundation
import NaturalLanguage

let maxTexts = 256
let maxInputBytes = 4 * 1024 * 1024

func fail(_ message: String) -> Never {
    let body = (try? JSONSerialization.data(withJSONObject: ["error": message])) ?? Data()
    FileHandle.standardError.write(body)
    exit(2)
}

let arguments = CommandLine.arguments
guard arguments.count == 3, arguments[1] == "embed" else {
    fail("usage: suar-memory embed INPUT.json")
}
guard let input = FileManager.default.contents(atPath: arguments[2]) else {
    fail("cannot read the input file")
}
guard input.count <= maxInputBytes else {
    fail("the input file is too large")
}
guard let texts = (try? JSONSerialization.jsonObject(with: input)) as? [String] else {
    fail("the input must be a JSON array of strings")
}
guard texts.count <= maxTexts else {
    fail("at most \(maxTexts) texts per call")
}
guard let model = NLEmbedding.sentenceEmbedding(for: .english) else {
    fail("the English sentence embedding is not available on this Mac")
}
var vectors: [Any] = []
for text in texts {
    if let vector = model.vector(for: text) {
        vectors.append(vector)
    } else {
        vectors.append(NSNull())
    }
}
let output: [String: Any] = [
    "model": "apple-nlembedding-sentence-en-r\(model.revision)",
    "dimension": model.dimension,
    "vectors": vectors,
]
guard let body = try? JSONSerialization.data(withJSONObject: output) else {
    fail("cannot encode the result")
}
FileHandle.standardOutput.write(body)
