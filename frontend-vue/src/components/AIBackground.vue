<template>
  <div class="ai-background">
    <canvas ref="canvasRef"></canvas>
    <div class="gradient-overlay"></div>
  </div>
</template>

<script setup>
import { ref, onMounted, onUnmounted } from 'vue'

const canvasRef = ref(null)
let ctx = null
let gridCanvas = null
let animationId = 0
let themeObserver = null
let particles = []
let cachedRgb = { r: 22, g: 93, b: 255 }
let reducedMotion = false
const particleCount = 40

class Particle {
  constructor(w, h) {
    this.x = Math.random() * w
    this.y = Math.random() * h
    this.vx = (Math.random() - 0.5) * 0.3
    this.vy = (Math.random() - 0.5) * 0.3
    this.radius = Math.random() * 1.5 + 0.5
  }

  update(w, h) {
    this.x += this.vx
    this.y += this.vy
    if (this.x < 0 || this.x > w) this.vx *= -1
    if (this.y < 0 || this.y > h) this.vy *= -1
  }
}

/**
 * 将 CSS 十六进制或 rgb(...) 颜色解析为 { r, g, b } 对象。
 */
const parseColorToRgb = (color) => {
  const value = String(color || '').trim()
  if (!value) return { r: 22, g: 93, b: 255 }

  if (value.startsWith('#')) {
    let hex = value.slice(1)
    if (hex.length === 3) {
      hex = hex.split('').map((c) => c + c).join('')
    }
    if (hex.length === 6) {
      return {
        r: parseInt(hex.slice(0, 2), 16),
        g: parseInt(hex.slice(2, 4), 16),
        b: parseInt(hex.slice(4, 6), 16),
      }
    }
  }

  const match = value.match(/rgba?\(([^)]+)\)/)
  if (match) {
    const parts = match[1].split(',').map((v) => parseFloat(v.trim()))
    if (parts.length >= 3) {
      return { r: parts[0], g: parts[1], b: parts[2] }
    }
  }
  return { r: 22, g: 93, b: 255 }
}

/**
 * 仅在初始化与主题切换时读取一次主题色并重绘离屏静态网格，避免每帧触发 getComputedStyle。
 */
const refreshThemeAndGrid = () => {
  const color = getComputedStyle(document.documentElement).getPropertyValue('--primary-color')
  cachedRgb = parseColorToRgb(color)
  rebuildGridCache()
}

/**
 * 预渲染静态背景网格到离屏 Canvas，单帧绘制只需一次 drawImage。
 */
const rebuildGridCache = () => {
  const canvas = canvasRef.value
  if (!canvas || !canvas.width || !canvas.height) return
  if (!gridCanvas) {
    gridCanvas = document.createElement('canvas')
  }
  gridCanvas.width = canvas.width
  gridCanvas.height = canvas.height
  const gctx = gridCanvas.getContext('2d')
  if (!gctx) return

  const step = 40
  gctx.clearRect(0, 0, gridCanvas.width, gridCanvas.height)
  gctx.strokeStyle = `rgba(${cachedRgb.r}, ${cachedRgb.g}, ${cachedRgb.b}, 0.03)`
  gctx.lineWidth = 1
  gctx.beginPath()
  for (let x = 0; x <= gridCanvas.width; x += step) {
    gctx.moveTo(x, 0)
    gctx.lineTo(x, gridCanvas.height)
  }
  for (let y = 0; y <= gridCanvas.height; y += step) {
    gctx.moveTo(0, y)
    gctx.lineTo(gridCanvas.width, y)
  }
  gctx.stroke()
}

const initParticles = (w, h) => {
  particles = []
  for (let i = 0; i < particleCount; i++) {
    particles.push(new Particle(w, h))
  }
}

/**
 * 渲染单帧粒子与近邻连线。
 */
const renderOnce = () => {
  const canvas = canvasRef.value
  if (!canvas || !ctx) return

  const w = canvas.width
  const h = canvas.height
  ctx.clearRect(0, 0, w, h)

  if (gridCanvas) {
    ctx.drawImage(gridCanvas, 0, 0)
  }

  ctx.fillStyle = `rgba(${cachedRgb.r}, ${cachedRgb.g}, ${cachedRgb.b}, 0.15)`
  for (let i = 0; i < particles.length; i++) {
    const p = particles[i]
    if (!reducedMotion) p.update(w, h)
    ctx.beginPath()
    ctx.arc(p.x, p.y, p.radius, 0, Math.PI * 2)
    ctx.fill()
  }

  // 使用距离平方预过滤，减少无效 Math.sqrt 计算
  const maxDistSq = 150 * 150
  ctx.lineWidth = 0.5
  for (let i = 0; i < particles.length; i++) {
    for (let j = i + 1; j < particles.length; j++) {
      const dx = particles[i].x - particles[j].x
      const dy = particles[i].y - particles[j].y
      const distSq = dx * dx + dy * dy
      if (distSq < maxDistSq) {
        const dist = Math.sqrt(distSq)
        ctx.strokeStyle = `rgba(${cachedRgb.r}, ${cachedRgb.g}, ${cachedRgb.b}, ${0.1 * (1 - dist / 150)})`
        ctx.beginPath()
        ctx.moveTo(particles[i].x, particles[i].y)
        ctx.lineTo(particles[j].x, particles[j].y)
        ctx.stroke()
      }
    }
  }
}

const stopAnimation = () => {
  if (animationId) {
    cancelAnimationFrame(animationId)
    animationId = 0
  }
}

const startAnimation = () => {
  if (animationId || document.hidden) return
  if (reducedMotion) {
    renderOnce()
    return
  }
  const tick = () => {
    if (document.hidden) {
      animationId = 0
      return
    }
    renderOnce()
    animationId = requestAnimationFrame(tick)
  }
  animationId = requestAnimationFrame(tick)
}

const handleVisibilityChange = () => {
  if (document.hidden) {
    stopAnimation()
  } else {
    startAnimation()
  }
}

const handleResize = () => {
  const canvas = canvasRef.value
  if (!canvas) return
  canvas.width = window.innerWidth
  canvas.height = window.innerHeight
  initParticles(canvas.width, canvas.height)
  rebuildGridCache()
  if (reducedMotion) renderOnce()
}

onMounted(() => {
  const canvas = canvasRef.value
  ctx = canvas?.getContext('2d') || null
  reducedMotion = window.matchMedia?.('(prefers-reduced-motion: reduce)')?.matches || false

  handleResize()
  refreshThemeAndGrid()

  themeObserver = new MutationObserver(() => refreshThemeAndGrid())
  themeObserver.observe(document.documentElement, {
    attributes: true,
    attributeFilter: ['data-theme'],
  })

  window.addEventListener('resize', handleResize)
  document.addEventListener('visibilitychange', handleVisibilityChange)
  startAnimation()
})

onUnmounted(() => {
  stopAnimation()
  window.removeEventListener('resize', handleResize)
  document.removeEventListener('visibilitychange', handleVisibilityChange)
  if (themeObserver) {
    themeObserver.disconnect()
    themeObserver = null
  }
  gridCanvas = null
})
</script>

<style scoped>
.ai-background {
  position: fixed;
  top: 0;
  left: 0;
  width: 100%;
  height: 100%;
  z-index: -1;
  background-color: var(--surface-0);
  pointer-events: none;
  overflow: hidden;
}

canvas {
  display: block;
}

.gradient-overlay {
  position: absolute;
  top: 0;
  left: 0;
  width: 100%;
  height: 100%;
  background: radial-gradient(circle at 50% 50%, transparent 0%, rgba(255, 255, 255, 0.25) 100%);
}
</style>
