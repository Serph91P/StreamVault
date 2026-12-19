import { fileURLToPath, URL } from 'node:url'
import { defineConfig, type Plugin } from 'vite'
import vue from '@vitejs/plugin-vue'
import { VitePWA } from 'vite-plugin-pwa'
import type { RuntimeCaching } from 'workbox-build'
import { minifySync as oxcMinify } from 'rolldown/utils'
import { compactProductionChunks } from './scripts/compact-production-chunks'

// Auth stays outside precache and SPA fallback. Only this public document route
// bypasses legacy HTTP-cache entries; JSON, other auth paths and methods do not.
export const publicLoginNavigation: RuntimeCaching = {
  urlPattern: ({ url, sameOrigin, request }) => sameOrigin
    && request.mode === 'navigate' && url.pathname === '/auth/login'
    && !request.headers.get('accept')?.includes('application/json')
    && request.headers.get('X-Requested-With') !== 'XMLHttpRequest',
  method: 'GET',
  handler: 'NetworkOnly',
  options: {
    plugins: [{
      // Workbox 7 ignores fetchOptions for navigation requests. Its supported
      // request hook preserves the original request while bypassing HTTP cache.
      requestWillFetch: async ({ request }) => new Request(request, { cache: 'no-store' }),
    }],
  },
}

function retryableSettingsPanelHost(): Plugin {
  const publicPath = '/assets/settings-panel-host-loader.js'
  const panelHostModule = fileURLToPath(new URL('./src/components/settings/SettingsPanelHost.vue', import.meta.url))

  return {
    name: 'streamvault-retryable-settings-panel-host',
    configureServer(server) {
      server.middlewares.use(publicPath, (_request, response) => {
        response.statusCode = 200
        response.setHeader('Content-Type', 'application/javascript')
        response.setHeader('Cache-Control', 'no-store')
        response.end(
          'export const loadSettingsPanelHost = (attempt) => ' +
          'import(`/src/components/settings/SettingsPanelHost.vue?retry=${encodeURIComponent(attempt)}`)'
        )
      })
    },
    generateBundle(_options, bundle) {
      const panelHostOutput = Object.values(bundle).find(
        output => output.type === 'chunk' && panelHostModule in output.modules,
      )
      if (!panelHostOutput || panelHostOutput.type !== 'chunk') {
        this.error('SettingsPanelHost output chunk was not generated')
      }
      const panelHostChunk = panelHostOutput.fileName
      const relativePanelHostChunk = panelHostChunk.replace(/^assets\//, './')
      const panelHostCss = new Set<string>()
      const visited = new Set<string>()
      const collectStaticCss = (fileName: string) => {
        if (visited.has(fileName)) return
        visited.add(fileName)
        const chunk = bundle[fileName]
        if (!chunk || chunk.type !== 'chunk') return
        chunk.imports.forEach(collectStaticCss)
        const metadata = (chunk as typeof chunk & {
          viteMetadata?: { importedCss?: Set<string> }
        }).viteMetadata
        metadata?.importedCss?.forEach(css => panelHostCss.add(css))
      }
      // The native retry import bypasses Vite's preload wrapper, including
      // CSS extracted into shared static dependencies. Preserve their order.
      collectStaticCss(panelHostChunk)
      if (panelHostCss.size === 0) {
        this.error('SettingsPanelHost CSS output was not generated')
      }
      const relativePanelHostCss = [...panelHostCss].map(fileName => fileName.replace(/^assets\//, './'))

      // SettingsView versions the helper URL by its compiled module URL because
      // this helper embeds build-specific chunk references. Every call imports
      // the real compiled panel chunk at a unique URL, so a rejected module-map
      // entry cannot poison a later user retry. Because this generated import
      // bypasses Vite's normal preload wrapper, restore the chunk's extracted
      // CSS dependency explicitly and resolve only after it has loaded.
      const references = `const panelUrl=${JSON.stringify(relativePanelHostChunk)},panelCssUrls=${JSON.stringify(relativePanelHostCss)};\n`
      const source = `const loadCss=(path,query)=>{const url=new URL(path,import.meta.url);if([...document.styleSheets].some(({href})=>href&&new URL(href).pathname===url.pathname))return;return new Promise((resolve,reject)=>{const link=document.createElement('link');link.rel='stylesheet';link.href=url.href+query;link.onload=()=>resolve();link.onerror=()=>{link.remove();reject(new Error('Settings panel stylesheet could not be loaded'))};document.head.append(link)})};
export const loadSettingsPanelHost=async attempt=>{const query='?retry='+encodeURIComponent(attempt);const[,panelModule]=await Promise.all([Promise.all(panelCssUrls.map(url=>loadCss(url,query))),import(panelUrl+query)]);return panelModule};
`
      // Assets emitted in generateBundle do not pass through renderChunk.
      const { code } = oxcMinify(publicPath, source, { compress: true, mangle: true })
      this.emitFile({
        type: 'asset',
        fileName: publicPath.slice(1),
        source: references + code,
      })
    },
  }
}

// https://vite.dev/config/
export default defineConfig({
  plugins: [
    vue(),
    compactProductionChunks(),
    retryableSettingsPanelHost(),
    VitePWA({
      registerType: 'prompt',
      // Workbox globs already enumerate these public static assets. Keep the
      // manifest metadata, but do not register a second copy in precache.
      includeAssets: [],
      includeManifestIcons: false,
      workbox: {
        globPatterns: ['**/*.{js,css,html,ico,png,svg,woff2,ttf}'],
        // Match the backend's canonical URLs, not Vite preview's root assets.
        modifyURLPrefix: {
          'push-sw.js': 'pwa/push-sw.js',
          'index.html': 'pwa/index.html',
          'images/': 'pwa/images/',
        },
        navigateFallback: 'pwa/index.html',
        // The backend appends its canonical /pwa/push-sw.js import when it
        // serves /sw.js. Do not generate a root-relative helper import: that
        // route is intentionally not a public static asset in production.
        // Prevent service worker from intercepting API, auth, and WebSocket paths
        navigateFallbackDenylist: [/^\/api\//, /^\/auth\//, /^\/ws/, /^\/eventsub/, /^\/health/],
        runtimeCaching: [
          publicLoginNavigation,
          {
            urlPattern: /^https:\/\/fonts\.googleapis\.com\/.*/i,
            handler: 'CacheFirst',
            options: {
              cacheName: 'google-fonts-cache',
              expiration: {
                maxEntries: 10,
                maxAgeSeconds: 60 * 60 * 24 * 365 // 1 year
              }
            }
          }
        ]
      },
      manifest: {
        name: 'StreamVault',
        short_name: 'StreamVault',
        description: 'Manage and monitor your Twitch streamers',
        theme_color: '#2a2c33',
        background_color: '#1a1b20',
        start_url: '/?source=pwa',
        scope: '/',
        display: 'standalone',
        orientation: 'portrait-primary',
        icons: [
          {
            src: '/android-icon-192x192.png',
            sizes: '192x192',
            type: 'image/png'
          },
          {
            src: '/icon-512x512.png',
            sizes: '512x512',
            type: 'image/png'
          },
          {
            src: '/maskable-icon-192x192.png',
            sizes: '192x192',
            type: 'image/png',
            purpose: 'maskable'
          },
          {
            src: '/maskable-icon-512x512.png',
            sizes: '512x512',
            type: 'image/png',
            purpose: 'maskable'
          }
        ]
      }
    })
  ],
  resolve: {
    alias: {
      '@': fileURLToPath(new URL('./src', import.meta.url)),
      // The app targets modern browsers; use Workbox Window's modern build instead of its ES5 entry.
      'workbox-window': 'workbox-window/build/workbox-window.prod.mjs'
    },
  },
  build: {
    // PERFORMANCE OPTIMIZATION
    rollupOptions: {
      output: {
        chunkFileNames: chunk => chunk.name === 'hls.min'
          ? 'assets/hls-[hash].js'
          : 'assets/[name]-[hash].js',
        manualChunks(id) {
          // Split vendor libraries for better caching
          if (id.includes('node_modules/vue/') || id.includes('node_modules/vue-router/')) {
            return 'vue-vendor'
          }
          // The app shell, runtime and shared primitives already load together.
          // Keep common feedback here without eagerly pulling in settings.
          if (/\/src\/(main|router\/index|services\/(api|api-real|session|storage|realtime|recording-status)|composables\/(useWebSocket|useTheme|useToast|useForceRecording)|stores\/(notifications|realtime|backgroundQueue))\.ts$/.test(id)
            || /\/src\/components\/(base\/|(?:LoadingSkeleton|EmptyState)\.vue)/.test(id)) {
            return 'app-shared'
          }
          // Recording and notification controls share the same channel data;
          // the global SettingsPanelHost and every route remain lazy entries.
          if (/\/src\/components\/(settings\/(RecordingSettingsPanel|NotificationSettingsPanel|ChannelSettingsPanel)|streamers\/StreamerSettingsFields|CleanupPolicyEditor)\.vue/.test(id)
            || /\/src\/composables\/(useRecordingSettings|useNotificationSettings|useFilenamePresets)\.ts$/.test(id)) {
            return 'channel-settings'
          }
        }
      }
    },
    // Keep Vite's native final minification after production compression.
    minify: true,
    // Force empty output directory to prevent build errors
    emptyOutDir: true,
    // More robust output directory handling
    outDir: 'dist'
  },
  worker: {
    plugins: () => [compactProductionChunks()],
  },
  // Development optimization
  server: {
    hmr: {
      overlay: false  // Disable error overlay for better development experience
    }
  }
})