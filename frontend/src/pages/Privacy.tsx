import LegalPage from '../components/LegalPage'
import { api } from '../lib/api'

const META = {
  title: 'Privacy — Nathan Blatter',
  description: 'Privacy policy for nathanblatter.com — what data is collected and how it is used.',
  canonical: '/privacy',
}

export default function Privacy() {
  return (
    <LegalPage
      load={api.privacy.get}
      meta={META}
      fallbackTitle="Privacy Policy"
      errorText="Unable to load the privacy policy right now."
    />
  )
}
