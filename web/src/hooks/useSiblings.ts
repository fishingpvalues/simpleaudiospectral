import { useEffect, useState } from "react"
import { api } from "@/lib/api"
import { parentDir, sibling } from "@/lib/path"

/** The tracks before and after `path` in its folder, in library order. */
export function useSiblings(path: string | null) {
  const dir = path == null ? null : parentDir(path)
  const [folder, setFolder] = useState<{ dir: string; names: string[] } | null>(null)

  useEffect(() => {
    if (dir == null) return
    let live = true
    api
      .ls(dir)
      .then(l => live && setFolder({ dir, names: l.files.map(f => f.name) }))
      .catch(() => {}) // the library panel reports a folder that cannot be read
    return () => {
      live = false
    }
  }, [dir])

  const names = folder?.dir === dir ? folder.names : []
  return { previous: sibling(path, names, -1), next: sibling(path, names, 1) }
}
