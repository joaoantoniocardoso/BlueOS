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
