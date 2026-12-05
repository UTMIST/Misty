// Persona selection is a playground feature, never proof of account ownership.
// This fake has no provider, HTTP client, token, or production state.
export function createGithubLinkPreview() {
  const linked = new Set();
  return {
    async request(action, personId) {
      if (action === 'confirm') linked.add(personId);
      if (action === 'unlink') linked.delete(personId);
      return {
        preview: true,
        status:
          action === 'start'
            ? 'awaiting_confirmation'
            : linked.has(personId)
              ? 'linked'
              : 'unlinked',
        login: 'playground-example',
      };
    },
  };
}
