import { UserManager } from 'oidc-client-ts';

// Entry of silent-renew.html, which the identity provider loads in a hidden iframe. It only hands the
// answer in its own address to the page that opened it, so it needs none of the provider's settings.
new UserManager({ authority: '', client_id: '', redirect_uri: '', automaticSilentRenew: false })
  .signinSilentCallback()
  .catch((error: unknown) => {
    console.error('Silent renewal callback error:', error);
  });
