import LegalPage from '../components/LegalPage'
import { api } from '../lib/api'

const META = {
  title: 'Terms & Conditions — Nathan Blatter',
  description: 'Terms and conditions for nathanblatter.com and its text messaging program.',
  canonical: '/terms',
}

export default function Terms() {
  return (
    <LegalPage
      load={api.terms.get}
      meta={META}
      fallbackTitle="Terms & Conditions"
      errorText="Unable to load the terms right now."
    />
  )
}
