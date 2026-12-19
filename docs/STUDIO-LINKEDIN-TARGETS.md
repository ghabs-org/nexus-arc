# LinkedIn campaigns

## Publishing as a member

In hosted Studio, enable **Share on LinkedIn** and OpenID Connect for the LinkedIn app. In Connectors → LinkedIn choose **Publish as myself**, then connect or reconnect and grant access. This requests `openid profile w_member_social`. Reconnecting replaces the prior grant. A profile-only connection cannot publish.

Open Workbench → Campaigns and select **Publish as myself** with your name. No organization route is needed. Save and validate the draft, review the exact author and copy, then approve. A separate confirmation is required to publish. After switching accounts, save a new revision and repeat validation and approval.

The save request uses `linkedin_member: true` and the selected `linkedin_urn` from the account’s `linkedin_targets` list. Studio derives the author from the signed-in user’s connection and rejects mismatches. Leave out `workflow_id`. An optional `source_run_id` must reference your completed workflow with the selected excerpt.

## Organization campaigns

Studio uses an operator-maintained `NEXUS_LINKEDIN_TARGETS` JSON object in the Studio process and workers. A workflow key maps to the exact LinkedIn `localizedName` and organization URN, not a member profile. Example **template** (substitute IDs from the page administrators; the placeholders deliberately fail validation):

```json
{
  "ArchiTech": {"organization":"Ghabs Org", "urn":"urn:li:organization:<GHABS_ID>", "source_workflow_id":"qb-07e488b4-social_content_creation"},
  "BioMe": {"organization":"BioSensAI", "urn":"urn:li:organization:<BIOSENSAI_ID>", "source_workflow_id":"<BIOME_WORKFLOW_ID>"}
}
```

If `source_workflow_id` is omitted, the key is the Studio workflow definition ID. A single shared workflow can have several named routes. Choose the correct product explicitly; copy is never classified or routed automatically. Only put public page metadata in this mapping; it is returned to signed-in campaign users. Existing drafts can be saved without a destination when setup is missing, but the built-in adapter will not validate or publish an unbound draft. Injected custom publishers do not inherit the built-in OAuth flow.

## Authorization

Use the existing Nexus LinkedIn OAuth app and secret store. The authorization service and validation worker need `NEXUS_LINKEDIN_CLIENT_ID` and `NEXUS_LINKEDIN_CLIENT_SECRET` for the same app. The app needs LinkedIn Community Management access. For the connector consent flow, include `openid profile`, `w_organization_social`, and `r_organization_admin` (or an existing `rw_organization_admin` grant) in `NEXUS_LINKEDIN_SCOPES`, retaining other required scopes. A sign-in grant alone is insufficient. Reauthorize through the normal owner-controlled consent process; no scope is silently added. Do not send tokens through campaign JSON. Team mode uses the signed-in campaign owner's stored connection only. A single grant can manage multiple pages; different members must use their own Nexus identities. Desktop mode uses the operator's `NEXUS_LINKEDIN_ACCESS_TOKEN`. The default REST version is 202611; set `NEXUS_LINKEDIN_API_VERSION` to a supported version when rotating it.

## Studio browser onboarding and preflight

Serve Studio at `/` and proxy `/auth/` to the matching Nexus webhook service on the same HTTPS origin. Register `/auth/linkedin/callback` on this origin. Use the same credential store, encryption key, LinkedIn app, API version and route mapping for auth, team Studio and workers. Configure only app-approved scopes (e.g. `NEXUS_LINKEDIN_SCOPES=openid profile` for a new minimal setup; retain any required existing grants). The explicit organization flow adds organization posting and read-admin unless write-admin already covers the latter. Ordinary browser login remains identity-only.

1. Sign in through GitHub/GitLab in this browser. Go to Connectors → LinkedIn. A chat-only session or desktop token is not this browser identity.
2. Check the organization permission box, select Connect or Reconnect and review the LinkedIn consent screen. Cancel if the account or permissions are wrong. On return, connected means stored credentials only.
3. Compare both configured names and numeric URNs against administrator records. Click Verify for ArchiTech and BioMe individually under the relevant account. These checks do not publish or approve. If either fails check the app, member role, grant expiry and exact localized page name. Never paste secrets into the UI, tickets or logs.
4. Confirm each matching route and copy in a saved draft, then Validate only. Stop before approval or publishing. Missing app, invalid mappings or unverifiable grants are rollout blockers. Roll back UI and auth service together if needed; disconnect/revoke grants separately through the account owner.

## Draft and review

In Workbench → Campaigns, choose a workflow/page. Optionally enter an owned, completed workflow run ID, load its saved output and retain only the exact LinkedIn excerpt. Clear the run ID for a separately edited draft. No workflow is launched. The API equivalent is `POST /api/workbench/campaigns/save` with `name`, `workflow_id` (route key), `linkedin_urn`, optional `source_run_id`, and `channels.linkedin.content`. The draft-only example is `examples/nexus-bot/scripts/linkedin_campaign_draft.py`.

Validate checks the active app grant, scope, approved administrator/content administrator role and exact page ID/name using LinkedIn's token introspection, organizationAcls and organizations endpoints. Approval requires the current revision and the full `linkedin_target` object returned by Studio. Changes to copy or route clear prior review. Live confirmation is separate, must echo that same revision and target, and rechecks authorization. A changed mapping requires saving a new revision. Never infer live access from an offline test or a generic publisher dry run.
