# Lesson Desk

A Flask and MongoDB portal for tutors, families, and students. Auth0 Universal Login authenticates accounts. MongoDB stores application roles, student links, schedules, lesson whiteboards and uploads, feedback, homework files, sessions, reminder deliveries, and invoice PDFs. The app looks up the role and account relationships for each protected request.

## Run locally

### Configure Auth0

1. Create a **Regular Web Application** with an Auth0 database connection. Enable the connection for the web application. Use an RS256-signed OpenID Connect ID token.
2. In that application's settings, add `http://localhost:3001/auth/callback` to **Allowed Callback URLs** and `http://localhost:3001/` to **Allowed Logout URLs**. The trailing slash in the logout URL matters.
3. Create a **Machine to Machine Application** and authorize it for the Auth0 Management API with `read:users`, `create:users`, `update:users`, `delete:users`, and `create:user_tickets`. Enable the same database connection for this client. Use the Auth0 tenant hostname and the credentials for each application in the corresponding `AUTH0_*` variables.
4. Turn off public sign-ups on the portal's database connection. If you use a dedicated test tenant, check its welcome email settings before provisioning test addresses. For an HTTPS deployment, set the web application's **Application Login URI** to the deployed `/login` URL so users can return to sign in from Auth0's password setup page.

If `AUTH0_DOMAIN` is a custom login domain, set `AUTH0_MANAGEMENT_AUDIENCE` to the **Identifier** under **Applications → APIs → Auth0 Management API**, such as `https://your-tenant.au.auth0.com/api/v2/`. Keep the trailing slash. Auth0 requires the default tenant domain in this identifier even when token requests and API calls use a custom domain. Using the custom domain as the audience causes HTTP 403 with “Service not enabled within domain.” With a default Auth0 tenant domain, leaving this variable blank uses `https://AUTH0_DOMAIN/api/v2/`. See [Auth0's explanation of this error](https://support.auth0.com/center/s/article/Service-not-enabled-within-domain).

[Auth0 Flask guide](https://developer.auth0.com/resources/guides/web-app/flask/basic-authentication) · [Account setup tickets](https://support.auth0.com/center/s/article/Invite-users-created-by-the-Management-API) · [OIDC logout configuration](https://support.auth0.com/center/s/article/Error-invalid-request-The-post-logout-redirect-uri-querystring-parameter-XXX-is-not-defined-as-a-valid-URL-in-Allowed-Logout-URLs)

### Enable student usernames without email

Use the same connection for adult email accounts and student username accounts. In a development tenant first:

1. Open **Authentication → Database → your connection → Attributes**. For an existing connection, choose **Activate** if shown.
2. Configure **Email**: enable **Use Email as Identifier**, set **Allow Signup with Email** to **Optional**, and turn off **Require email on user profile**. Keep email enabled so existing adult accounts can still sign in.
3. Add/configure **Username**: enable **Use Username as Identifier**, set **Allow Signup with Username** to **Optional**, and turn off **Require username on user profile** so adults do not need usernames. Set the length to allow 3–15 characters. Save.
4. Keep password authentication enabled and public sign-ups disabled. Enable the connection for both portal applications. Test adult email and student username login before applying to production.

These are Auth0's [Flexible Identifiers settings](https://auth0.com/docs/authenticate/database-connections/activate-and-configure-attributes-for-flexible-identifiers), which support identifiers independently of profile requirements. The portal requires a username for new students and an email for adults. Enabling the older **Requires Username** option alone does not remove the email requirement. Auth0's [username-only account guidance](https://support.auth0.com/center/s/article/Is-it-possible-to-create-users-using-username-and-password-instead-of-the-email-password-combination) confirms Flexible Identifiers supports accounts with no email or phone.

Use New Universal Login; Auth0 documents Flexible Identifiers as [generally available with limitations](https://auth0.com/docs/authenticate/database-connections/flexible-identifiers-and-attributes), including the Universal Login requirement. No paid-plan requirement is specified in that documentation. If the Attributes controls are missing in your tenant, check availability with Auth0 support before provisioning username-only accounts.

Run `flask --app portal init-db` after upgrading to replace the old email-only unique index and add the username index. In **Accounts**, enter a username and choose **Save username** for an existing student who does not yet have one. Once saved, usernames cannot be renamed in the portal. The app updates that student's existing Auth0 user; their password, student links, lessons, and homework remain attached to the same subject. Existing email logins still work. Grant `update:users` to the Management API client for this operation. If Auth0 fails, the username remains reserved and marked pending; save the same username again after fixing the connection or permission. A confirmed Auth0 username conflict releases the reservation so you can choose another.

Share the student's **Setup link** with their parent so they can choose a password. Username-only students cannot receive email reset messages; administrators can generate a new link after confirming the family's identity. The portal uses [password-change tickets addressed by Auth0 user ID](https://auth0.com/docs/api/management/v2/tickets/post-password-change). Sign-in authorization always uses the verified Auth0 subject, never a matching username or email claim.

### Start the app

```bash
cp .env.example .env
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Set `SECRET_KEY` to the generated value and fill in the Auth0 variables in `.env`. `APP_TIMEZONE` is the default IANA timezone for accounts without a saved preference, legacy schedules, and the weekly reminder worker. The example uses `Asia/Shanghai`. Signed-in accounts initialize their timezone from the device and can change it in **Settings**.

```bash
docker compose up --build -d
docker compose ps
```

Open [Lesson Desk](http://localhost:3001). The local stack includes a single-node MongoDB replica set, the Flask web process, a background worker for bookings, invoices, and lesson reminders, and a [Mailpit inbox](http://localhost:8025). The replica set enables scheduling and invoicing transactions and live photo updates. Mailpit captures invoice and lesson reminder emails on your machine.

Opening the other local address (`localhost` or `127.0.0.1`) redirects to `APP_BASE_URL` so sign-in sessions and the Auth0 callback use the same hostname.

Auth0 requests allow 30 seconds locally for discovery, token exchange, and signing keys; deployed origins keep a 10-second timeout. Set `AUTH0_HTTP_TIMEOUT` to override this in seconds. A connectivity failure shows “Auth0 sign-in is temporarily unavailable” and logs the exception type without callback parameters or tokens. Start a fresh sign-in after a timeout, since authorization codes can only be used once.

The MongoDB service sets `GLIBC_TUNABLES=glibc.pthread.rseq=1` to use per-thread allocator caches. This works around the [MongoDB allocator incompatibility with Linux kernels 6.19–7.0.13](https://jira.mongodb.org/browse/SERVER-121912), including affected Docker Desktop kernels. It preserves the existing database volume, with a potential allocator performance cost. After upgrading Docker Desktop to a kernel fixed in 7.0.14 or later and using MongoDB 8.0.30 or later, you can remove this setting to restore per-CPU caches. If an existing container failed with this kernel error, run `docker compose up -d --wait` to recreate it with the updated configuration.

### Provision the test accounts

Run this in a development tenant and database. Choose a password that meets the connection's password policy when prompted.

```bash
docker compose exec web flask --app portal seed-demo
```

| Role | Default sign-in identifier |
| --- | --- |
| Admin | `demo-admin@example.test` |
| Tutor | `demo-tutor@example.test` |
| Parent | `demo-parent@example.test` |
| Student | `demo-student` (username; no email) |

The command creates the four users in Auth0 and adds a linked tutor, parent and student, weekly hours, a scheduled lesson, an uninvoiced completed lesson, and a homework assignment to MongoDB. Rerunning it reuses the accounts and fixture. Pass `--email-domain your-test-domain.example` if your tenant uses a different domain, or `--student-username another-name` for a different student username. For a database seeded before username support, first save `demo-student` as the original demo student's username in **Accounts**; this keeps the existing fixture. To switch accounts, choose **Sign out**, finish signing out of Auth0, then choose **Continue with Auth0** and enter the other account's credentials. The portal requests a fresh login so Auth0 does not silently reuse the previous account. Use separate browser profiles to exercise multiple roles together.

For a fresh operational database, provision the first administrator and give them the returned password setup link.

```bash
docker compose exec web flask --app portal bootstrap-admin \
  --name "Portal Admin" --email "admin@your-domain.example"
```

Administrators create other accounts and manage student links and learning topics from the portal. When creating a parent in **Accounts**, add each child's name and username to create and link their student accounts together. The onboarding email is queued after all accounts are ready and includes the parent's setup link and each child's username and setup link. If Auth0 setup fails, retry with the same parent and child details to finish the pending family. New parents without children also receive an onboarding email; share setup links privately for other accounts. Each student can be linked to one parent and multiple tutors. One parent can have multiple students. In **Students & topics**, add topics such as **Year 7 Mathematics** and **Chinese**, each with its own tutor, AUD lesson rate, and weekly target. Open an existing topic to edit its name or rate. Existing booked lessons keep their recorded rates; newly created lessons use the current topic rate.

In **Accounts → Directory**, choose **Delete account** and confirm to delete the local account and its Auth0 sign-in. Another administrator must delete your own account. Deletion ends portal sessions, removes family and tutor links, and stops affected automatic weekly bookings. The email and username become available for a fresh account with a new ID; that account does not inherit the deleted account's records or access. Existing lesson, homework and invoice history is preserved, with only a name and deletion audit information kept separately in `account_history`. Children of a deleted parent keep their active accounts and can be linked to another parent. Deleting an unfinished family also removes its pending child accounts and any partially created sign-ins, so the same family details can be entered again. The confirmation explains that deleting an Auth0 identity also removes that sign-in from other apps sharing it.

Grant the Management API client [`delete:users`](https://auth0.com/docs/api/management/v2/users/delete-users-by-id) before using account deletion. If Auth0 fails, access ends immediately and the directory shows **Deletion pending**; retry **Delete account** after fixing the provider settings. Identifiers stay reserved until the sign-in has been removed. Accounts deleted by older versions are cleaned up automatically when their email or username is entered for a new account, including family creation, so earlier deletions no longer block reuse.

In **Accounts → Directory**, edit a name and choose **Save name** to update the name shown in Lesson Desk. Administrators can edit any active account's name, including their own.

### Give an existing Auth0 user access

Users in the same Auth0 tenant and database connection can use their existing credentials across applications. Enable that connection for the Lesson Desk **Regular Web Application** under **Applications → Applications → Lesson Desk → Connections** (or the connection's **Applications** tab). `AUTH0_CONNECTION` must name that database connection, and `AUTH0_DOMAIN` must refer to the same tenant. See [Auth0's connection configuration guidance](https://support.auth0.com/center/s/article/Enabling-Multiple-Database-Connections-for-a-Single-Application).

Sign in as an administrator, open **Accounts → Link an existing Auth0 account**, and enter the existing email, a display name, and the Lesson Desk role to grant. For example, enter `christophelee2004@icloud.com` and choose the role that account should have in this demo. Choose **Grant portal access**, then sign in with that account's existing password. If more than one identity matches, supply its **User ID** from **Auth0 → User Management → Users**. The portal verifies the identity against the [Auth0 Management API](https://auth0.com/docs/manage-users/user-search/get-users-by-id-or-email), using the existing `read:users` permission.

If you need to add the first administrator without signing in to the portal, use:

```bash
docker compose exec web flask --app portal link-auth0-user \
  --name "Christophe Lee" --email "christophelee2004@icloud.com" --role admin
```

This explicitly links the verified Auth0 user ID to a local role. It does not create another Auth0 user, reset a password, or change metadata used by other apps. It can also finish an inactive, pending portal account left by an earlier attempt to create an account for that email. Already active portal accounts must use the directory's role controls. Sign-in still checks the verified subject rather than automatically trusting an email match. Users in a different tenant need a separate identity setup; enabling a connection only shares users within its tenant.

## Workflows

On phones, Lesson Desk uses a compact header, fixed bottom tabs, a **More** sheet, and touch-sized form controls, including iPhone safe areas. Lessons, feedback, homework, availability, announcements, invoices, and account settings remain available. The whiteboard requires a computer or tablet; phones show **Join call** on lesson details and use a separate call room. Opening a whiteboard URL on a phone shows a larger-screen notice without starting the board or camera preview.

| Role | Actions |
| --- | --- |
| Admin | Create or link existing Auth0 users, assign roles, and link students to parents and tutors. Set a separate AUD lesson rate for each learning topic. Edit tutor, parent, and individual student availability. Schedule single or repeating lessons outside saved availability. Add, edit, and remove shared announcements and attachments. Edit saved invoices, resend their PDFs, and retry stopped invoice email deliveries. |
| Tutor | Set weekly lesson targets for each topic, schedule single or repeating lessons, edit weekly availability and preferred hours, and request or review changes using mutual availability. Record completion with required parent feedback and optional student feedback, or cancellation with a reason. Attach assignment files, see submissions live, grade and complete homework with optional marked files and feedback, and create, edit, and resend invoices. Use shared lesson whiteboards, subscribe to the lesson calendar, and manage shared announcements. |
| Parent | Set separate weekly and temporary availability and preferred hours for each student. Read announcements and see unread counts. View upcoming and past lessons with parent feedback, request or review changes, and download invoices. View all linked children's homework and their submissions and marking; upload and submit completed work on a child's behalf. Use lesson whiteboards and subscribe to the family lesson calendar. |
| Student | Sign in with a username, view assignments and tutor attachments, upload documents or photos, remove submitted files, submit completed work, and read student feedback and returned marking. Use lesson whiteboards and subscribe to their lesson calendar. |

- **Settings** is available to every role. Times and pickers use a 12-hour clock with AM/PM by default; choose a 24-hour clock or another IANA timezone in preferences. The first signed-in browser visit saves the device timezone unless one is already selected. Lesson and exception timestamps are stored as UTC instants. Weekly availability stores UTC reference endpoints and its recurrence timezone; ongoing bookings also retain their creation timezone, so changing preferences changes the display without shifting saved lessons or their daylight saving rules. Reminder emails use each recipient's timezone and clock preference. Tutors, parents, and students can switch off relevant email notifications independently; weekly lessons, daily reminders, invoices (parents), and homework assignments (families) or submissions (tutors) are all enabled by default. Turning one off also stops its queued emails before delivery; in-app notifications remain available.
- Administrators use **Accounts → Edit availability** or **Availability → Manage availability for** to add, edit, and remove a tutor's, parent's, or student's weekly and temporary hours. Times are shown in the administrator's selected timezone. Student edits preserve inherited family hours as a separate calendar. In **Lessons → Schedule lesson**, administrators select a tutor, student, and learning topic and can book outside both calendars, including temporary unavailability. Repeating admin bookings retain that override when the worker adds future lessons. Account links, topic rates, future dates, and overlapping lesson checks still apply.
- Adding a parent queues a green-and-cream HTML welcome email with a plain-text alternative. It includes account setup, child sign-in details, per-student availability, lessons, whiteboards, calls, rescheduling, the cancellation fee policy in bold, progress and invoices. Existing Auth0 parents keep their password. If children are linked after the welcome is sent, their parent receives a follow-up with their individual usernames and password setup links. Links are generated at delivery, can be used once, and expire after 24 hours; no passwords or setup tickets are stored in the queue. The worker rechecks family links before sending credentials. **Accounts → Parent onboarding emails** shows delivery progress and errors; administrators can retry after three unsuccessful attempts. Missing mail configuration does not consume attempts. Keep the worker running with the same Auth0 Management API and SMTP configuration as the web process. An administrator can still generate a private **Setup link** when a link expires.
- Tutors edit their own repeating and temporary hours on a compact weekly calendar. Parents choose a student in **Availability** and set that student’s separate hours and preferences; switching students preserves each calendar. Students inherit earlier shared family hours until their parent first customizes their calendar. After customization, their own calendar applies, including an empty calendar with no available hours. The full 24-hour grid uses colour, half-hour cells, labels every two hours, and a vertical editor alongside it on wider screens. Select a coloured cell or an interval in the editor to edit or remove hours. Temporary intervals default to one hour and can be adjusted. Preferred hours remain bookable alongside other available hours; temporary unavailability takes precedence over weekly, extra, and preferred hours. New bookings and change requests use the selected student’s hours together with the tutor’s hours. Both calendars and mutual start times update when the tutor chooses another student; **Refresh availability** fetches the current times on demand. Submission and approval recheck the full duration, repeats, availability, and bookings. Both the student and tutor are protected from overlapping bookings. Occupied times, including the tutor’s other students’ lessons, appear as unavailable in booking previews and change calendars without exposing those students’ details.
- Availability shows a live clock in the account's timezone and selected 12/24-hour format. Both tables highlight the current day and mark the current time; the temporary calendar only shows that marker when the displayed week contains today.
- Administrators can remove a topic link in **Students & topics**. This stops adding automatic weekly lessons for that topic while preserving recorded lessons and invoices.
- New bookings default to **Weekly, until stopped**. The lesson title defaults to the current goal in the selected topic, and tutors can edit it. The whiteboard shows the lesson title. Each topic can have separate weekly sessions and targets. Ongoing bookings preserve the local weekday and time, reserve future weeks, and automatically keep at least twelve weeks of lessons ahead through the worker and calendar views. Every new occurrence is checked against current availability and bookings. If a future week cannot be created, a visible reminder explains the problem; correct availability to resume, or stop the booking and choose a new time. **Stop weekly booking** removes its future scheduled lessons and withdraws their pending change requests; finalized lessons remain. Single lessons and a fixed run of 1–52 weeks are also available.
- Open **Whiteboard** from any lesson for a full-page board with a visible grid, lesson date/title/student, and current viewers. Pen strokes, text, and object moves are shared during editing, then saved with revision conflict handling. The pen has colour/thickness presets, a thickness slider, and a personal colour row saved per account in this browser. Select the pen or Shapes to open drawing settings; the first canvas click closes the panel without drawing. Shapes include rectangles, squares, ellipses, circles, triangles, pentagons, hexagons, and octagons, with border colour/thickness and optional fill. Escape closes an open panel first, then selects the select tool. Drag empty space to select an area, drag objects to move them, or hold Space to pan. Shift straightens pen strokes (snapping near horizontal/vertical), constrains rectangles/ellipses to squares/circles, and snaps lines to 45° increments. The circled **?** menu lists shortcuts, including undo/redo, copy/paste, duplication, deletion, and zoom. The tutor can enable or disable the student calculator throughout the lesson; it starts disabled for students. Templates include blank Cartesian axes, a Cartesian plane numbered −10 to 10 on both axes, empty circular-function axes, an empty unit circle, and an empty two-way table. Drag PDFs or images onto the board, or use **PDF / image**. Every PDF page becomes an annotatable board image. Files can be up to 8 MB, PDFs up to 40 pages, and each lesson can retain up to 200 uploaded pages and images. **Download PNG** includes the lesson date and student name in the filename and exports all board content, including content outside the current view; larger boards are scaled to fit a maximum of 32 megapixels. Live presence expires after 30 seconds without a heartbeat; abandoned previews expire after eight seconds. Saved content remains until removed.
- Collaborators' cursors have names and stable colours, follow board coordinates through pan/zoom, and disappear when the pointer leaves or its presence expires. Hold **Shift** while dragging an image's bottom-right handle to preserve its proportions. Resizing text or notes changes wrapping and automatically grows the height to fit, keeping the font size and whole words. **Ctrl/⌘ V** pastes clipboard images through the same validated upload flow as file imports; object copy/paste still works, and text editors retain normal paste behavior.
- Open **Calendar subscription** to create a private iCal URL for Apple Calendar, Google Calendar, Outlook, or another calendar app. Tutors see their lessons, students see their own lessons, and parents see lessons for their currently linked children. Subscribe by URL for updates; **Download iCal file** imports a snapshot. Feeds include the previous 90 days and upcoming lessons, extend ongoing bookings at least twelve weeks ahead, and reflect cancellations and time changes. Calendar apps choose their refresh interval. **Regenerate link** invalidates the old URL, and **Revoke link** disables the subscription. Anyone with the private URL can read its lesson names and times.
- The existing worker queues an email when a scheduled lesson is within the next 24 hours. On Sundays at 18:00 in `APP_TIMEZONE`, it queues a summary for the coming Monday–Sunday. Tutors, linked parents, and students with email addresses receive their respective schedules; username-only students receive reminders through their parent. Delivery records prevent routine duplicate reminders. The worker checks the current lesson and account links before sending, skips cancelled or rescheduled reminders, retries mail failures up to three times, and records the delivery state. Missing SMTP configuration does not consume attempts. Both reminder types require the worker to keep running and the same SMTP settings used for invoices.
- Setup banners appear across signed-in pages when weekly availability, required billing details, student links or learning topics are missing. Parents see missing availability separately for each student, with a link to that student’s calendar. Tutors and administrators also see reminders about stopped email deliveries or weekly bookings requiring attention.
- Administrators and tutors can publish, edit, or remove shared announcements and attach PDF, Word, UTF-8 text files or photos. Upload up to five files per request, each up to 8 MB; an announcement can retain up to twenty attachments. Parents can download them from the announcement. The latest three announcements appear on the lessons page. Announcements are shared with all parents, so use them for general updates. The navigation shows a counter for unread announcements. Opening the announcement list or an individual announcement marks the displayed content as read; editing an announcement makes its new version unread again. **Important announcement → Pop up next time parents open the website** shows a dialog for each parent. Choosing **Close**, pressing Escape, or opening the full announcement records that version as read, and this persists across sessions. There is no separate **Mark as read** button. Saving with the pop-up option checked creates a new version for parents to see. **Show as a banner** adds start and end times in the configured timezone; only the title and a **Read more** link appear in the banner, and it disappears automatically at the end time.
- A parent requesting a change less than 24 hours before the original start must acknowledge the contract warning. The tutor can waive the charge or bill the original lesson in full. When charged, the original time remains a separate invoice line and the new lesson is scheduled separately. An approved change without a charge moves the existing booking.
- The outcome form adapts to the selection. **Completed** shows required parent feedback and optional student feedback. **Cancelled** shows an optional cancellation reason and the late-cancellation charge option when applicable. **Didn't attend** needs no feedback and can only be recorded after the scheduled end. Tutors can record completion before the scheduled end time when a lesson was held early. Each audience sees its own feedback. Previously saved single-field feedback remains visible to the student. Parents can open **Past lessons & feedback** to read parent feedback. Completed lessons and no-shows use the full lesson rate. Only cancellations made less than 24 hours before the start can be charged at the tutor's discretion; exactly 24 hours or earlier is free. Editing a cancellation preserves the original cancellation time.
- Tutors can attach assignment resources and grade completed homework. They can also upload and submit student work on the student's behalf; the submission records the tutor as its source, and tutors can remove files they uploaded. Marked files, grades, and written feedback are optional. A tutor can explicitly choose **Completed offline** to mark homework completed and grade it even if no work has been submitted; families see that the tutor recorded completion offline. Submissions can contain photos, PDF, Word (.doc or .docx), UTF-8 text files, and written notes. Each assignment supports up to 100 files and 500 MB of original uploads across assignment, submission, and marked files. Large documents are stored in MongoDB GridFS; HEIC, PNG, and other photos are converted to compact JPEGs. Students and linked parents can remove submission attachments. Adding/removing files or saving revised notes reopens the homework for completion; earlier grades, marked files, and feedback remain available and are labeled as belonging to an earlier submission.
- Assigning homework creates in-app notifications for the student and linked parent and queues email for each account with an address. A family submission notifies the tutor in-app and by email. Opening the in-app notification rechecks access to the homework. The worker skips queued emails if the family link or submission changes before sending.
- **Assign homework** starts with **Include a due date** checked. Selecting a student defaults to the day before their next scheduled lesson with that tutor, in the tutor's timezone. Tutors can edit the date or untick the checkbox to omit it. With no upcoming lesson, the date stays blank until chosen. If the next lesson is later today, the default is yesterday so the deadline still precedes that lesson; change it or untick the option when assigning work during that lesson.
- Each invoice includes every finalized, uninvoiced lesson for the selected parent and tutor, across that parent's children. New invoices open as drafts; parents cannot see or download them until the tutor sends them. The PDF uses the tutor's ABN and contact details and lists lesson times and amounts. It excludes feedback, cancellation reasons, and lesson outcomes. Paid invoices are tracked separately from overdue invoices. An unpaid balance becomes overdue after the due date in the configured timezone.
- Tutors can open **Edit invoice** for their own invoices; administrators can edit any invoice. Update recipient and supplier details, due date, payment status and instructions, notes, lesson line descriptions, times, and amounts. Add several manual lesson times in one edit, plus positive adjustments or negative credits; the total is recalculated from all lines. Choose **Add manual lesson** for each new time, enter its start, end, and amount, and choose a student and topic already on the invoice when there is more than one pair. Use **Delete lesson** to remove a manual row before saving. Lesson links remain attached to the original invoice. Collapsed read-only panels show each lesson's saved plan, time, outcome, feedback, whiteboard notes, and nearby homework; only the editable general feedback appears in the email. New drafts start with the tutor's saved lesson feedback. With OpenRouter configured, **Draft from lesson records with AI** uses invoiced lesson plans, times, saved feedback, whiteboard work, and related homework submissions and marking to prepare one reviewable general message, including strengths, weaknesses, and future work. It does not send or save the draft. **Save changes** regenerates the PDF, while **Save and send PDF** queues the email. Editing and resending wait while an email is being sent, and concurrent edits require a reload. Stopped invoice deliveries still require an administrator to resume them.
- Earlier invoices from the separate **Invoice System** MongoDB can be imported into the same history with `flask --app portal import-invoice-system`. The imported records keep their original invoice and reference numbers, item quantities and prices, notes, addresses, and previous versions. Their PDFs can be downloaded, including prior versions. The old system did not record payment status or verified parent account emails, so these records show **Not recorded** for payment and are visible only to the assigned tutor and administrators. They are read-only and never enter the email queue. A repeated import skips source IDs already present.
- After a tutor sends an invoice draft, the worker emails a download link to the saved PDF with a green-and-cream HTML summary and a plain-text alternative. Both versions include each invoiced lesson time, line amount, the edited general feedback, total, due date, website link, and contact guidance. Individual lesson feedback remains available in the invoice editor as read-only reference and is omitted from the email. Editors can add or delete manual lesson times; these inherit the student and topic from a linked invoice lesson and do not create or link a lesson record. Invoices are not attached to emails; parents sign in to download them through the portal, and the link always serves the current saved PDF. The visible From header, Reply-To header, and SMTP envelope sender all use `MAIL_FROM`, so invoice replies go to the configured sender address. The SMTP relay must authorize that sender address. Restart the worker after changing mail environment variables (recreate it when using Compose). Invoice history shows delivery progress and a reason whenever email has not been sent, including missing mail configuration or the SMTP failure. After three unsuccessful attempts, automatic delivery stops. An administrator opens **Email delivery → Retry email** to resume with up to three further attempts; tutors and parents cannot resume stopped deliveries. Missing mail configuration does not consume attempts. Expired worker leases count toward the three-attempt limit. MongoDB transactionally assigns each lesson to at most one invoice.

- Administrators can open **Email notifications** to review pending, sent, failed, and skipped emails, including homework alerts, lesson reminders, onboarding, invoices, and each invoice resend. Open a row to see the email body, including HTML and plain-text versions when available. New sent emails keep a snapshot of the rendered body so later edits do not change the preview. Private onboarding setup links are replaced with placeholders; invoice PDFs are not stored in email history. Older sent emails have no body snapshot and cannot be previewed accurately. Run `init-db` after upgrading to index the history and backfill existing invoice, reminder, and onboarding queue records. Earlier invoice deliveries already replaced by a resend or unsent draft cannot be reconstructed.

Parents can follow the screenshots in [View an updated invoice as a parent](docs/view-updated-invoice-as-parent.md).

## Deploy with your own services

### Import Invoice System history

Export the old records as MongoDB Extended JSON, then securely copy that file to the host running the intended Lesson Desk website. Run `init-db` there and replace the example email with the active portal tutor who owns the invoices. The export includes recipient addresses and invoice details, so keep it private and remove it after import.

```bash
# On the Invoice System host:
docker exec invoices-mongo mongosh invoices_db --quiet --eval \
  'print(EJSON.stringify({invoices:db.invoices.find().toArray(),recipients:db.recipients.find().toArray()}))' \
  > invoice-system-export.json

# On the intended Lesson Desk host, after securely transferring that file:
docker compose exec -T web flask --app portal import-invoice-system \
  --source-export - --tutor-email tutor@example.com --dry-run < invoice-system-export.json
docker compose exec -T web flask --app portal import-invoice-system \
  --source-export - --tutor-email tutor@example.com < invoice-system-export.json
```

Review the dry-run count before importing; the recovered Invoice System database contains 175 invoices. The import validates all source records before writing and can be rerun after an interrupted transfer. No parent access is inferred from a name or address. If both databases are reachable from one host, `--source-uri` (or `INVOICE_SYSTEM_MONGO_URI`) can be used instead of `--source-export`.

The time preferences upgrade also uses `init-db` to add UTC reference times and the original `APP_TIMEZONE` to older weekly availability and recurring bookings. Run it with the existing site timezone before changing that environment setting. New weekly schedules retain their creation timezone; editing one in another timezone saves the revised rule in the editor's timezone.

Run `flask --app portal init-db` once with the production environment, then run the web process and the worker against the same database. After this upgrade, `init-db` labels earlier tutor–student links **General lessons**, associates their existing lessons with that topic, preserves their rates and targets, and replaces the pair-only enrollment index with a topic-aware unique index. It also creates recurrence, whiteboard, announcement attachment/read-state, per-student availability, onboarding and reminder queue indexes. The existing `invoice-worker` command now handles parent onboarding and lesson reminders as well as invoices and recurring bookings. Keep it running continuously, including Sunday evenings, so 24-hour reminders and the 18:00 weekly digest are queued on time. Keep it running even when email is disabled: it also extends ongoing weekly bookings. Use a MongoDB replica set or Atlas with a private authenticated connection. Configure the HTTPS origin in `APP_BASE_URL` and in the Auth0 callback and logout allowlists. Use an SMTP relay with `SMTP_SECURITY=starttls` or `ssl`, its required credentials, and an authorized `MAIL_FROM` address.

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
flask --app portal init-db
gunicorn --bind 0.0.0.0:3001 --workers 2 --threads 12 --timeout 60 'portal:create_app()'
# In a separate process with the same environment:
flask --app portal invoice-worker
```

Preserve the configured hostname in the reverse proxy's `Host` header. For homework uploads, allow request bodies of at least 501 MiB and a request timeout of at least five minutes at the proxy (for Nginx, `client_max_body_size 501m;` and appropriate proxy timeouts). For the live homework feed, allow streaming responses through the proxy and disable response buffering for the homework live endpoints. The Compose database and mail catcher are configured for local development.

## MCP server

Lesson Desk includes a local stdio MCP server with tools for invoices, lessons, availability, course plans, billing profile, account settings, and notifications. It uses a token tied to one active portal account and applies that account's role and ownership rules on every call. The `update_invoice` tool accepts a `manual_lessons` array to add several lesson times in one update; its existing `manual_lesson` field still accepts one. Each manual entry takes `start`, `end`, `amount`, and `reference_index` (the index of a linked lesson line whose student and topic it inherits). Rescheduling through MCP follows the same request and approval process as the website. Time inputs use the token holder's saved timezone.

After starting the Compose stack and running `init-db`, create a token for the account that will use the server:

```bash
docker compose exec web flask --app portal issue-mcp-token --email tutor@example.com
```

Save the token in your MCP client's environment configuration. For a client that launches stdio servers, use the absolute path to this repository's `scripts/lesson-desk-mcp` as the command, with `LESSON_DESK_MCP_TOKEN` set to the printed token. The wrapper runs the server in a short-lived Compose container connected to the existing database. Keep `docker compose up -d` running. On a host where Python can reach the configured MongoDB directly, `python -m portal.mcp_server` also starts the stdio server. Do not put the token in `.env` shared by the web and worker services.

The token ID is printed alongside the token. For a username-only account, issue one with `--account-id` instead of `--email`. Revoke it with `docker compose exec web flask --app portal revoke-mcp-token --token-id TOKEN_ID`. Tokens are stored as hashes, and disabling or deleting the portal account also prevents access. The MCP server exposes no HTTP listener.

## Lesson planning, calls, and discussions

Tutors, parents, and students have a **Course plans** page with one plan per student's learning topic. Tutors can edit Markdown, attach resources, and set timeline goals with dates and no time field; families can read plans and download attached resources. The highlighted current goal follows the timeline, achieved goals are crossed out, and tutors can update their checkboxes. Tutors alone can download plan JSON or open the colored, copiable **Schema**. Downloaded JSON includes the text and timeline; attached files stay in the portal and are not embedded in exports. Tutors can import JSON to replace a plan; older exports with goal timestamps remain compatible. **Delete course plan** asks for confirmation before removing the plan, goals, resources, and course comments, while keeping the learning topic and lessons. Tutors can leave each lesson's separate Markdown agenda empty. Revision checks protect course and lesson plans against overwrites from another tab.

Assignments, announcements, plans, and comments support Markdown with a formatting toolbar and preview. Rendered text passes through an HTML allowlist sanitizer. Comment bodies use a bordered box and serif font, with headings kept smaller than author names. Posting, replying, and editing share one editor; replying or editing highlights the selected comment and offers Cancel. Comment images use authenticated attachment routes, rather than arbitrary embedded image URLs. Comments support multiple replies, optional images, author-only editing, and an edited timestamp. Lesson and course comments notify the tutor; announcement comments notify administrators. Notifications appear in the sidebar and persist until read. Tutors and administrators can review all announcement threads; families only see discussions belonging to their household. Students can now read announcements and their attachments.

Parents can cancel an upcoming lesson from its details. They see the consistency message, can try rescheduling, and can give an optional reason. Cancellation within 24 hours requires an additional acknowledgement of the contract terms. Cancellation takes effect immediately. The tutor sees a reminder on their next visit and must review the fee decision before the lesson can enter an invoice. Only late cancellations can be charged. Review uses the recorded cancellation time even when the tutor returns days later.

Every non-cancelled lesson's whiteboard has **Join call** for its assigned tutor, student, and linked parent. Default devices begin preview and microphone testing automatically when the whiteboard loads, subject to browser permission. **Join call** opens camera and microphone settings in a popup on the same page; joining places small participant videos over the whiteboard. When a camera is off, a microphone icon pulses while that person speaks. Camera and microphone icon buttons toggle devices, and source selections apply immediately. Settings, a microphone level, speaker test, and a short local microphone recording remain available during a call. A silence warning appears after seven seconds without microphone input while the mic is on. Network warnings cover offline/interrupted signaling and low bandwidth, latency, or packet loss. Native WebRTC uses compressed Opus audio and VP8 video when supported, low resolution/frame rates, and reduced video bitrate under poor conditions to favor audio. Media travels encrypted between browsers; the portal stores only expiring call presence and signaling. Microphone test recordings stay in the browser. Camera/mic access requires HTTPS outside localhost.

Configure `CALL_ICE_SERVERS` as a JSON array of WebRTC ICE servers. The default public STUN server supports ordinary networks. For reliable calls across restrictive firewalls/NAT, configure your TURN relay with `CALL_TURN_URLS` (comma-separated `turn:`/`turns:` URLs) and `CALL_TURN_SECRET` (coturn shared secret). The server issues temporary per-user credentials; it never sends the shared secret to the browser. Alternatively supply an appropriate ICE server configuration in `CALL_ICE_SERVERS`. Call media quality depends on participants' networks and devices.

Call setup chooses one initial offerer and attaches the answering camera/microphone to the offered media channels. Signaling retries brief delivery failures and only acknowledges messages after processing them. Remote video plays muted through a separate element from remote audio, so audio autoplay restrictions cannot blank the picture. When a browser blocks sound, **Enable audio** provides an explicit playback gesture. A moving microphone meter confirms captured/received audio activity; verify audible playback as well. If media cannot connect across two different networks despite successful local testing, check TURN reachability and credentials; STUN alone cannot provide a relay. Prefer relay URLs covering UDP and TCP, plus TLS when supported by the relay.

Students and parents can open lesson whiteboards only once the scheduled lesson start time arrives; this restriction also applies to the integrated call, state, live updates, exports, and resources. Tutors can prepare boards earlier. The select tool uses the normal pointer and navigation uses scrolling/zooming without a separate pan tool. Pen strokes are smoothed automatically. Both Cartesian templates include a grid; the empty version omits numbers. Templates also include a two-set Venn diagram. Whiteboard text recognizes `$…$`, `$$…$$`, `\\(…\\)`, `\\[…\\]`, and TeX commands using a locally bundled MathJax renderer. The text editor shows a private live preview when LaTeX is detected and hides that panel for ordinary text.

### Optional AI drafting

Set `OPENROUTER_API_KEY` on the server to enable tutor-triggered drafting. `OPENROUTER_PLAN_MODEL` defaults to `google/gemini-2.5-flash-lite`; `OPENROUTER_FEEDBACK_MODEL` defaults to `google/gemini-3.1-flash-lite`. Both can be overridden independently with compatible models. The retired `google/gemini-2.5-flash` setting is automatically replaced with the current feedback default. The plan model receives the course plan and current goals. Feedback generation appears when **Completed** is selected and receives the saved lesson plan, course plan, whiteboard objects, and a rendered whiteboard snapshot. This material is sent to OpenRouter and its selected provider only when a tutor requests generation. Generated drafts appear directly in the editors for review before saving. A loading animation appears while generation runs; failures preserve existing saved text. Drafts can be regenerated immediately. Without an API key, all manual planning and feedback workflows remain available.

Run `flask --app portal init-db` after upgrading to create the new plan, discussion, notification, cancellation-review, call-presence/signaling, and AI-request indexes. Existing records remain compatible. New dependencies are listed in `requirements.txt`; rebuild the app image or install those requirements before restarting.

[OpenRouter chat API](https://openrouter.ai/docs/api/api-reference/chat/send-chat-completion-request) · [WebRTC connections](https://developer.mozilla.org/en-US/docs/Web/API/WebRTC_API/Connectivity) · [Markdown rendering](https://python-markdown.github.io/reference/) · [HTML sanitization](https://nh3.readthedocs.io/en/stable/)

## Deploy with GitHub Actions

The [deployment workflow](.github/workflows/deploy.yml) runs on pushes to `main`, or manually from **Actions → Deploy to Ubuntu → Run workflow** with `main` selected. Deployments run one at a time.

Add these repository secrets under **Settings → Secrets and variables → Actions** ([GitHub's secrets guide](https://docs.github.com/en/actions/how-tos/write-workflows/choose-what-workflows-do/use-secrets)):

| Secret | Value |
| --- | --- |
| `SSH_HOST` | Ubuntu server hostname or IP address. |
| `SSH_USER` | SSH login user, such as `ubuntu`. |
| `SSH_PRIVATE_KEY` | Complete private key without a passphrase; add its public key to the server user's `~/.ssh/authorized_keys`. |
| `SSH_PORT` | Optional SSH port; defaults to `22`. |

On the server, clone this repository into `~/lesson-desk`, check out `main` with its upstream configured, and prepare `.env` as described above. Install Git, Docker, and the Docker Compose plugin. The SSH user must be able to run Docker without `sudo` and pull from the repository without prompts, including repository credentials if it is private. Allow SSH connections from the GitHub Actions runner.

The workflow connects over SSH and runs:

```bash
cd ~/lesson-desk
git pull --ff-only
docker compose up -d --build
```

A failed pull stops deployment before rebuilding. SSH uses [`StrictHostKeyChecking=accept-new`](https://man.openbsd.org/ssh_config.5#StrictHostKeyChecking) to accept the server's host key on the first connection from each fresh runner. No `KNOWN_HOSTS` secret or environment variable is required.

## Run the integration tests

Use a disposable MongoDB replica set. Each test uses and removes its own randomly named test database. The suite substitutes a test identity provider and sends mail to a local SMTP fixture.

```bash
pip install -r requirements-test.txt
AUTH0_CONNECTION=Username-Password-Authentication \
  TEST_MONGO_URI='mongodb://localhost:27017/?replicaSet=rs0' python -m pytest -q
```

The explicit Auth0 connection keeps the test identity fixtures independent of a different connection saved in `.env`. An optional real-browser regression verifies both audio/video directions, two negotiated media channels, blocked-audio recovery, and camera toggling using fake devices and disposable test accounts:

```bash
pip install playwright
python -m playwright install chromium
RUN_BROWSER_TESTS=1 TEST_MONGO_URI='mongodb://localhost:27017/?replicaSet=rs0' \
  python -m pytest -q tests/test_call_browser.py
```

Set `BROWSER_EXECUTABLE` to an existing Chrome/Chromium executable to use it instead of downloading Chromium. Browser media tests run on loopback and do not verify TURN or connectivity between real student/tutor networks.

[PyMongo transactions](https://www.mongodb.com/docs/languages/python/pymongo-driver/current/crud/transactions/) · [MongoDB change streams](https://www.mongodb.com/docs/manual/changestreams/) · [ABN check digits](https://abr.business.gov.au/Help/AbnFormat)
