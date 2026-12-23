declare module 'vuetify/lib/framework' {
  import Vuetify from 'vuetify'

  export default Vuetify
}

declare module 'vuetify/lib/locale/*' {
  import { VuetifyLocale } from 'vuetify/types/services/lang'

  const locale: VuetifyLocale

  export default locale
}
