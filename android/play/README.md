# registry.coffee Play submission worksheet

Use [the listing](en-US) for the English (US) store entry. Confirm the developer
display name and public support contact in Play Console. Verify the support inbox
receives mail. The screenshots are mobile browser captures of the actual app
with synthetic coffee and shot data. Compare against the Play-installed app
before using them. Retake any shot that differs. Confirm photo reading is
enabled or remove that bullet. If registration is closed, disclose the invite
requirement before the first paragraph.

## App content and access

- Provide https://registry.coffee/privacy/ and https://registry.coffee/delete-account/
  only after deployment. Test the latter while signed out on mobile. A member
  starts in Setup → Account → Request account deletion. The web page opens
  a pre-addressed message with a manual fallback. Sending the email initiates
  the request. The operator verifies ownership, follows the existing
  [account erasure procedure](../../docs/app/RUNNING.md), checks completion and
  responds within the published 30 days. Test on a disposable account first.
- Declare account creation by username and password. Indicate restricted access.
  Give Google an isolated, working member login directly in the App access form.
  Seed sample gear and a bag, accept current terms, test on a fresh phone and
  keep it usable during review. Never supply owner credentials. Reviewer steps
  are Sign in → Today → Log shot → Save shot → Coffees → select the bag.
- Proposed answers for review are no ads, no in-app purchases, no public chat,
  no public user content and no gambling. Confirm the live app and any external
  content against the actual IARC questions. Answer the target audience and
  country questions based on intended users. Terms require age 13 or older
  and local capacity to contract. Do not target children by default.
- Verify app ownership, target API eligibility, signing, all pre-launch warnings
  and the Play Console policy status at submission. Complete identity and real
  Android device verification outside this repository.

## Data safety draft

Review the deployed service, browser behavior, infrastructure logging, provider
contracts and [privacy policy](../../src/coffeedata/templates/privacy.html)
before attesting. Include the web app served by the Trusted Web Activity.
The rows below are candidates for the form, not a certification.

| Data | Collection and purposes | Checks before submitting |
| --- | --- | --- |
| User IDs and authentication | Required username, account ID, password processed and hash retained for account management and security | Confirm log retention and consent records |
| Email address | Optional recovery, notices, verification and optional marketing | Confirm marketing settings and Resend processing |
| Other user content | Equipment, coffee and shot records for functionality, optional notes | Check private Hugging Face datasets and aggregate insights choices |
| Photos | Optional bag uploads for identification and storage | Confirm EXIF removal, Anthropic processing, retention and disclosure before upload |
| App interactions and in-app search history | Usage analytics includes page events, filters, link clicks and literal search strings | Check collector status, unlinked counts retained permanently and no private fields in events |
| Approximate location | Analytics can derive country, region and city from shortened IP | Confirm when enabled, no precise GPS collection expected |
| Diagnostics, network and device information | Request status, time, user ID, IP, browser and URL for operations and abuse prevention | Check Google Cloud logs and whether device or other IDs apply |

Confirm TLS for every transfer before checking encryption in transit. Do not
mark stored data ephemeral. Assess each processor against the Play service
provider exception before answering sharing questions. Verify any roaster
reporting is aggregated and de-identified. Confirm deletion removes associated
records and explain any retention exceptions. This app is not ad supported.

## Test plan

1. **Internal** — Install from Play on a fresh Android device. Verify launch
   without browser chrome, the sign-in session after restart, open signup or
   the invitation path, setup and password recovery. Test a second account
   on the same device for data isolation. Try camera permission denial and
   manual entry, label reading, airplane mode, reconnection, duplicate saves,
   Android Back, large text and dark mode. Confirm deletion can be requested
   in-app and from a browser with the app uninstalled.
2. **Closed** — For a new personal account, recruit 15–20 willing testers as
   a buffer. Maintain at least 12 continuously opted in for 14 days. Internal
   testing alone does not qualify. Have internal testers leave that track
   before joining closed testing. Confirm the eligibility counter in Console.
3. **Feedback** — Record anonymized tester ID, opt-in date, build, device,
   task, expected and actual outcome, issue link, fix and retest date.
   Ask what was difficult when logging the second shot and retrieving the
   first recipe. Do not record credentials. Keep the roster private.
4. **Production application** — After eligibility, describe actual recruitment,
   engagement, feedback, changes made and evidence of readiness. Resolve any
   crashes and policy warnings first. Production access requires Google's review.

Suggested invitation for the developer to send after the track is live

> Would you try registry.coffee on Android? Please join using [opt-in link]
> and stay opted in for at least 14 days. Log a few espresso shots, revisit a
> bag and tell me where you get stuck. Send the phone model and what happened
> to [feedback address]. Please leave out passwords and personal information.

[Testing requirements](https://support.google.com/googleplay/android-developer/answer/14151465)
 · [Deletion](https://support.google.com/googleplay/android-developer/answer/13327111)
 · [Data safety](https://support.google.com/googleplay/android-developer/answer/10787469)
 · [Graphics](https://support.google.com/googleplay/android-developer/answer/9866151)
