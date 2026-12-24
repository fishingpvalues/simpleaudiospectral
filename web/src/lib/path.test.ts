import { describe, expect, it } from "vitest"
import { baseName, exportFileName, extOf, parentDir, sibling } from "./path"

describe("path helpers", () => {
  it("splits paths", () => {
    expect(baseName("a/b/c.flac")).toBe("c.flac")
    expect(parentDir("a/b/c.flac")).toBe("a/b")
    expect(parentDir("c.flac")).toBe("")
  })

  it("upper-cases the extension", () => {
    expect(extOf("x.flac")).toBe("FLAC")
    expect(extOf("x.tar.gz")).toBe("GZ")
  })

  it("names the PNG after the file and the view", () => {
    expect(exportFileName("Music/01 Song.flac", { t0: 12.34, t1: 20.25 })).toBe("01 Song.12.3-20.3s.png")
  })
})

describe("sibling", () => {
  const names = ["1.flac", "2.flac", "3.flac"]
  it("steps through the folder and stops at its ends", () => {
    expect(sibling("a/b/2.flac", names, 1)).toBe("a/b/3.flac")
    expect(sibling("a/b/2.flac", names, -1)).toBe("a/b/1.flac")
    expect(sibling("a/b/3.flac", names, 1)).toBeNull()
    expect(sibling("a/b/1.flac", names, -1)).toBeNull()
  })
  it("has no answer for an unknown file, and no slash at the root", () => {
    expect(sibling("a/x.flac", names, 1)).toBeNull()
    expect(sibling(null, names, 1)).toBeNull()
    expect(sibling("1.flac", names, 1)).toBe("2.flac")
  })
})
