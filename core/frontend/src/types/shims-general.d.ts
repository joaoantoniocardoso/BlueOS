declare module '*.svg' {
  const value: string
  export default value
}

declare module '*.jpg' {
  const value: string
  export default value
}

declare module '*.png' {
  const value: string
  export default value
}

declare module '*.glb' {
  const value: string
  export default value
}

declare module 'vue-tooltip-directive' {
  import { Component, PluginObject } from 'vue'

  const VueTooltipDirective: PluginObject<{ component: Component }>

  export default VueTooltipDirective
}

// The vuex export map hides its types. A path in tsconfig.json also changes what bun loads in the tests
declare module 'vuex' {
  import Vuex from 'vuex/types/index.d.ts'

  export * from 'vuex/types/index.d.ts'
  export default Vuex
}
