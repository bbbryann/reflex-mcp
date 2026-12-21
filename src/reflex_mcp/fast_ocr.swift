import Foundation
import Vision
import AppKit
import CoreGraphics

struct OCRResult: Codable {
    let ok: Bool
    let engine: String
    let ms: Int
    let text: String
    let lines: [String]
    let error: String?
}

func emit(_ res: OCRResult) {
    let enc = JSONEncoder()
    enc.outputFormatting = [.withoutEscapingSlashes]
    if let data = try? enc.encode(res), let str = String(data: data, encoding: .utf8) {
        print(str)
    } else {
        print("{\"ok\":false,\"engine\":\"macos_ane_vision\",\"ms\":0,\"text\":\"\",\"lines\":[],\"error\":\"encode_failed\"}")
    }
}

func parseRect(_ s: String) -> CGRect? {
    let parts = s.split(separator: ",").compactMap { Double($0.trimmingCharacters(in: .whitespaces)) }
    guard parts.count == 4, parts[2] > 0, parts[3] > 0 else { return nil }
    return CGRect(x: parts[0], y: parts[1], width: parts[2], height: parts[3])
}

let t0 = DispatchTime.now()
let args = Array(CommandLine.arguments.dropFirst())

var imagePath: String? = nil
var roiRect: CGRect? = nil
var screenRect: CGRect? = nil
var accurate = false
var langs = ["en-US", "zh-Hant", "zh-Hans"]

var i = 0
while i < args.count {
    let a = args[i]
    if a == "--roi", i + 1 < args.count {
        roiRect = parseRect(args[i + 1])
        i += 2
    } else if a == "--screen-rect", i + 1 < args.count {
        screenRect = parseRect(args[i + 1])
        i += 2
    } else if a == "--accurate" {
        accurate = true
        i += 1
    } else if a == "--langs", i + 1 < args.count {
        langs = args[i + 1].split(separator: ",").map { String($0).trimmingCharacters(in: .whitespaces) }
        i += 2
    } else if !a.hasPrefix("-") && imagePath == nil {
        imagePath = a
        i += 1
    } else {
        i += 1
    }
}

var cgImage: CGImage? = nil

if let srect = screenRect {
    let tmp = "/tmp/ff_ocr_\(ProcessInfo.processInfo.processIdentifier).png"
    let proc = Process()
    proc.executableURL = URL(fileURLWithPath: "/usr/sbin/screencapture")
    proc.arguments = ["-x", "-R", "\(Int(srect.origin.x)),\(Int(srect.origin.y)),\(Int(srect.width)),\(Int(srect.height))", tmp]
    try? proc.run()
    proc.waitUntilExit()
    if proc.terminationStatus == 0 {
        let url = URL(fileURLWithPath: tmp)
        if let src = CGImageSourceCreateWithURL(url as CFURL, nil) {
            cgImage = CGImageSourceCreateImageAtIndex(src, 0, nil)
        }
    }
    try? FileManager.default.removeItem(atPath: tmp)
} else if let path = imagePath {
    let url = URL(fileURLWithPath: path)
    if let src = CGImageSourceCreateWithURL(url as CFURL, nil) {
        cgImage = CGImageSourceCreateImageAtIndex(src, 0, nil)
    }
}

guard var img = cgImage else {
    emit(OCRResult(ok: false, engine: "macos_ane_vision", ms: 0, text: "", lines: [], error: "failed_to_load_or_capture_image"))
    exit(1)
}

if let roi = roiRect {
    let bounded = roi.intersection(CGRect(x: 0, y: 0, width: img.width, height: img.height))
    if !bounded.isNull && bounded.width > 0 && bounded.height > 0, let cropped = img.cropping(to: bounded) {
        img = cropped
    }
}

let request = VNRecognizeTextRequest()
request.recognitionLevel = accurate ? .accurate : .fast
request.usesLanguageCorrection = accurate
request.recognitionLanguages = langs

let handler = VNImageRequestHandler(cgImage: img, options: [:])
do {
    try handler.perform([request])
    let observations = request.results ?? []
    let lines = observations.compactMap { $0.topCandidates(1).first?.string }
    let elapsed = Int((DispatchTime.now().uptimeNanoseconds - t0.uptimeNanoseconds) / 1_000_000)
    emit(OCRResult(ok: true, engine: "macos_ane_vision", ms: elapsed, text: lines.joined(separator: "\n"), lines: lines, error: nil))
} catch {
    let elapsed = Int((DispatchTime.now().uptimeNanoseconds - t0.uptimeNanoseconds) / 1_000_000)
    emit(OCRResult(ok: false, engine: "macos_ane_vision", ms: elapsed, text: "", lines: [], error: error.localizedDescription))
    exit(1)
}
