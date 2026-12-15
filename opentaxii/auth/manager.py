import structlog

log = structlog.getLogger(__name__)


class AuthManager:
    '''Manager responsible for authentication.

    Manager uses API instance ``api`` for basic auth operations and
    provides additional logic on top.

    :param `opentaxii.auth.api.OpenTAXIIAuthAPI` api:
        instance of Auth API class
    '''

    def __init__(self, server, api):
        self.server = server
        self.api = api

    def authenticate(self, username, password):
        '''Authenticate a user.

        :param str username: username
        :param str password: password

        :return: auth token
        :rtype: string
        '''
        return self.api.authenticate(username, password)

    def get_account(self, token):
        '''Get account for auth token.

        :param str token: auth token

        :return: an account entity
        :rtype: `opentaxii.entities.Account`
        '''
        return self.api.get_account(token)

    def update_account(self, account, password):
        '''Create or update an account.

        NOTE: Additional method that is only used in the helper scripts
        shipped with OpenTAXII.
        '''
        taxii1, taxii2 = self.server.servers
        # TAXII 2 permissions use collection UUIDs across all API roots.
        permissions = account.permissions
        collection_ids = set()
        if taxii2 and any(isinstance(p, list) for p in permissions.values()):
            _, roots = taxii2.persistence.get_api_roots()
            collection_ids = {
                str(collection.id)
                for root in roots
                for collection in taxii2.persistence.get_collections(root.id)
            }

        for colname, permission in list(permissions.items()):
            if isinstance(permission, list):
                known = colname in collection_ids
            else:
                known = taxii1 and taxii1.persistence.get_collection(colname)
            if not known:
                log.warning("update_account.unknown_collection", collection=colname)
                account.permissions.pop(colname)
        account = self.api.update_account(account, password)
        return account

    def get_accounts(self):
        return self.api.get_accounts()

    def delete_account(self, username):
        return self.api.delete_account(username)
