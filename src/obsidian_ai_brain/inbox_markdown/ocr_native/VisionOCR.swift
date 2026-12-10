import Foundation
import Vision

struct OCRObservation: Codable {
    let text: String
    let confidence: Float
    let x: Double
    let y: Double
    let width: Double
    let height: Double
}

struct OCRPayload: Codable {
    let languages: [String]
    let observations: [OCRObservation]
}

guard CommandLine.arguments.count >= 2 else {
    FileHandle.standardError.write(Data("Usage: vision-ocr <image> [languages]\n".utf8))
    exit(2)
}

let imageURL = URL(fileURLWithPath: CommandLine.arguments[1])
let requestedLanguages = CommandLine.arguments.count >= 3
    ? CommandLine.arguments[2].split(separator: ",").map(String.init).filter { !$0.isEmpty }
    : ["zh-Hans", "en-US"]

let request = VNRecognizeTextRequest()
request.recognitionLevel = .accurate
request.usesLanguageCorrection = true
request.recognitionLanguages = requestedLanguages

do {
    let handler = VNImageRequestHandler(url: imageURL, options: [:])
    try handler.perform([request])
    let results = (request.results ?? []).sorted {
        let yDifference = abs($0.boundingBox.midY - $1.boundingBox.midY)
        if yDifference > 0.012 {
            return $0.boundingBox.midY > $1.boundingBox.midY
        }
        return $0.boundingBox.minX < $1.boundingBox.minX
    }
    let observations = results.compactMap { observation -> OCRObservation? in
        guard let candidate = observation.topCandidates(1).first else { return nil }
        return OCRObservation(
            text: candidate.string,
            confidence: candidate.confidence,
            x: observation.boundingBox.minX,
            y: observation.boundingBox.minY,
            width: observation.boundingBox.width,
            height: observation.boundingBox.height
        )
    }
    let payload = OCRPayload(languages: requestedLanguages, observations: observations)
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.withoutEscapingSlashes]
    let data = try encoder.encode(payload)
    FileHandle.standardOutput.write(data)
    FileHandle.standardOutput.write(Data("\n".utf8))
} catch {
    FileHandle.standardError.write(Data("\(error.localizedDescription)\n".utf8))
    exit(1)
}
