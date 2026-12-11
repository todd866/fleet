// avail-important PATH
//
// Prints one integer: the bytes macOS reports as "available for important usage" on PATH's volume. That is
// what `df` reports as free, plus purgeable content the system deletes on demand when something important
// needs the room (iCloud-optimised originals, Messages attachments, caches). It is the figure in
// System Settings > Storage, and the one fleet's "is there enough space" decisions go by
// (fleet/diskfree.py). Anything else, and it exits 1: the caller then keeps `df`'s figure.
//
// Build: tools/avail-important/build.sh (swiftc -O, into bin/avail-important). No Xcode is needed to run it.
import Foundation

let args = CommandLine.arguments
guard args.count == 2 else {
    FileHandle.standardError.write("usage: avail-important PATH\n".data(using: .utf8)!)
    exit(1)
}
guard let values = try? URL(fileURLWithPath: args[1]).resourceValues(forKeys: [.volumeAvailableCapacityForImportantUsageKey]),
      let capacity = values.volumeAvailableCapacityForImportantUsage, capacity >= 0 else {
    FileHandle.standardError.write("avail-important: no available capacity for \(args[1])\n".data(using: .utf8)!)
    exit(1)
}
print(capacity)
