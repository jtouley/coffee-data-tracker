# registry.coffee for Google Play

This Trusted Web Activity launches the existing HTTPS app using Android Browser
Helper. The browser owns sign-in, storage, camera permissions and offline behavior.
The proposed application ID is `coffee.registry.app`. Confirm it before the first
upload because Play uses it as the permanent identifier.

## Self-service rollout

1. Bootstrap the owner first. Keep the default invite gate until ready to accept
   public registrations. Check that the server sees distinct client addresses
   behind the production proxy. Limits are five attempts per address in 15
   minutes and 100 total per hour, per process. Public-signup verification
   emails are capped separately at 60 per 24 hours so at least 30 of the 90
   daily sends stay available for password resets and account alerts. Cold
   starts reset these counters. Monitor signups, mail and storage. Public
   registration exposes username availability and permits members without
   verified email.
2. Set Terraform `open_signup=true` for the app and the GitHub repository
   variable `OPEN_SIGNUP=1` for site builds. Coordinate deployment of the app
   and site, including the updated legal pages and acceptance date. For local
   development set `OPEN_SIGNUP=1` in both processes. Check that /signin offers
   Create account, /join?start=1 requires no invite, and /join#CODE still works.
3. To close registration, disable the app flag first and rebuild the site with
   the variable unset. Existing accounts remain. Switching policy versions
   prompts members to accept the displayed terms again.

## Internal testing and release

1. Use JDK 17 or 21, Android SDK platform 36 and Android build tools. Set
   ANDROID_HOME and run `./gradlew lintRelease bundleRelease` from this folder.
   Sign the release bundle under build/outputs/bundle/release with your upload
   key using Android Studio or jarsigner. Keep keys and passwords outside Git.
2. Create the Play Console app, enable Play App Signing and upload to internal
   testing. Copy the **app signing** certificate SHA-256 fingerprint (colon
   separated, distinct from the upload certificate) into Terraform
   `play_signing_sha256`. Deploy and verify
   https://app.registry.coffee/.well-known/assetlinks.json returns that value.
   Without verification the browser may show its address bar.
3. Install from Play on a real device. Test cold start, registration, invite and
   reset links, camera, offline shots, sign-out and account deletion requests.
   Check that the app opens without a browser bar. Increment versionCode for
   every subsequent upload.
4. Supply screenshots, feature graphic, icon, support details, content rating,
   reviewer access, testing requirements and accurate Data safety disclosures.
   Review stored shots, photos, account details, email and usage collection.
   Verify https://registry.coffee/privacy/ and https://registry.coffee/delete-account/.
   Confirm the deletion request process meets Play requirements before submission.

## Draft listing

**registry.coffee**

Log espresso shots, track your grinder settings and dial in each bag.

Keep a record of your espresso at the machine. Add your grinder and basket,
find your coffee, then log each shot. Review past shots by bag so you can
pick up where you left off. An account is required.

## GitHub releases

The [Android workflow](../.github/workflows/android.yml) runs on launcher PRs
and changes on main. Download the android-test artifact within 14 days.
Install registry-debug.apk on a test device only. It is debug signed and may
show a browser bar. Uninstall before installing the Play build since the
certificates differ. Never upload the debug APK or registry-unsigned.aab.

1. Finish Play identity, device and contact checks. Confirm the package name,
   create the app and choose the store language, price and countries. The
   proposed settings are English (US), free, Food & Drink. See [Play preparation](play/README.md).
2. In GitHub create a protected environment named play-upload restricted to main
   with required reviewer approval. Generate an upload key with Android Studio
   on a trusted device, or use the existing upload key if already registered.
   Keep an encrypted backup. Set environment secrets PLAY_UPLOAD_KEYSTORE_BASE64
   (base64 of the binary keystore), PLAY_UPLOAD_ALIAS, PLAY_STORE_PASSWORD and
   PLAY_KEY_PASSWORD. Never send a key in chat or commit one.
3. Run Android on main with version_code 1 (or a higher unused integer),
   sign enabled and internal_draft disabled. Download the play-upload artifact
   within 7 days. Check the SHA-256 file and use **registry-upload.aab** for
   the first manual Play upload. Enable Play App Signing. Back up the public
   signing certificate separately from the private upload key.
4. Set repository variable PLAY_SIGNING_SHA256 to the Play app signing SHA-256
   fingerprint. OPEN_SIGNUP=1 controls both the site and infrastructure.
   Unset keeps registration invite-only. Variable changes alone do not deploy.
   Run the Terraform apply workflow on main, inspect the plan and approve it.
   Rebuild the site after the app is ready. Confirm the public registration
   status and matching legal dates on the site and app. Check the domain link
   on the Play-installed build with
   `adb shell pm get-app-links coffee.registry.app`. Expect app.registry.coffee
   to be verified. Do not trust a public debug certificate.
5. For later builds only, optionally enable Android Publisher API in Google
   Cloud. Grant a dedicated service account access to this one Play app and
   permission to release to testing tracks only. Configure Workload Identity
   Federation restricted to this repository, main, the Android workflow and
   the protected play-internal environment. Store PLAY_WIF_PROVIDER and
   PLAY_SERVICE_ACCOUNT as environment variables there. Require approval.
   Run Android with a higher version code, sign and internal_draft enabled.
   The job preserves completed internal releases and refuses pending releases.
   Avoid concurrent Play Console edits. Inspect the draft in Play Console,
   confirm its scope, then release to testers there. No production upload
   is automated.
