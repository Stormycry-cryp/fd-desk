import { useState, type RefObject } from "react"
import { useIsFetching } from "@tanstack/react-query"
import { domToBlob } from "modern-screenshot"
import { Button } from "./controls"
import { toast } from "./overlays"

const render = async (node: HTMLElement) => {
  await document.fonts.ready
  await Promise.all([...node.querySelectorAll("img")].map((i) => (i.complete ? null : new Promise((r) => ((i.onload = r), (i.onerror = r))))))
  node.classList.add("snap")
  try {
    const blob = await domToBlob(node, { scale: 2, backgroundColor: "#ffffff", width: node.offsetWidth, height: node.offsetHeight, style: { margin: "0" } })
    if (!blob) throw new Error("生成图片失败")
    return blob
  } finally {
    node.classList.remove("snap")
  }
}

export const SnapActions = ({ target, name, ready = true }: { target: RefObject<HTMLElement | null>; name: string; ready?: boolean }) => {
  const fetching = useIsFetching()
  const [busy, setBusy] = useState<"copy" | "save" | null>(null)
  const off = !ready || fetching > 0 || !!busy
  const run = async (k: "copy" | "save") => {
    const node = target.current
    if (!node) return
    setBusy(k)
    try {
      if (k === "copy") {
        await navigator.clipboard.write([new ClipboardItem({ "image/png": render(node) })])
        toast("已复制图片", { tone: "ok", ms: 1500 })
      } else {
        const url = URL.createObjectURL(await render(node))
        const a = document.createElement("a")
        a.href = url
        a.download = `${name}.png`
        a.click()
        setTimeout(() => URL.revokeObjectURL(url), 2000)
      }
    } catch (e: any) {
      toast(e?.message ?? "生成图片失败", { tone: "error" })
    } finally {
      setBusy(null)
    }
  }
  return (
    <>
      <Button size="sm" icon="copy" loading={busy === "copy"} disabled={off} onClick={() => run("copy")}>
        复制图片
      </Button>
      <Button size="sm" variant="primary" icon="download" loading={busy === "save"} disabled={off} onClick={() => run("save")}>
        下载 PNG
      </Button>
    </>
  )
}
