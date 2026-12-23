from Acquisition import aq_base
from collections import defaultdict
from plone import api
from Products.PluggableAuthService.interfaces.plugins import IAuthenticationPlugin
from urllib.parse import urlparse
from ZODB.POSException import ConflictError
from zope.annotation.interfaces import IAnnotations
from zope.component.hooks import setSite

import logging
import os
import requests
import time
import transaction

logger = logging.getLogger("pas.plugins.kimug.utils")


def is_log_active():
    return api.portal.get_registry_record("pas.plugins.kimug.log", default=False)


def get_redirect_uri() -> tuple[str, ...]:
    """Get the main redirect_uri from environment variables."""
    website_hostname = os.environ.get("WEBSITE_HOSTNAME")
    if website_hostname is not None:
        redirect_uri = f"https://{website_hostname}"
    elif website_hostname and "localhost" in website_hostname:
        redirect_uri = f"http://{website_hostname}"
    else:
        redirect_uri = "http://localhost:8080/Plone"
    redirect_uri = f"{redirect_uri}/acl_users/oidc/callback"
    return (redirect_uri,)


def set_oidc_settings(context):
    """Set the needed OIDC settings so that Keycloak and Keycloak-apps can be used as authentication source."""
    conn = None
    try:
        api.portal.get()
        logger.info("Site found with api.portal.get()")
    except api.exc.CannotGetPortalError:
        logger.info("Site not found with api.portal.get(), setting it with setSite()")
        # Startup subscriber: the connection must be closed, a leaked one keeps
        # its storage read snapshot open (and its table locks with it).
        conn = context.database.open()
        try:
            site = conn.root()["Application"]["Plone"]
        except KeyError:
            logger.warning("Could not find Plone site, not setting OIDC settings")
            conn.close()
            return
        setSite(site)
    try:
        _set_oidc_settings()
    finally:
        if conn is not None:
            transaction.abort()
            setSite(None)
            conn.close()


def _set_oidc_settings():
    if oidc := get_plugin("oidc"):
        realm = os.environ.get("keycloak_realm", "plone")
        client_id = os.environ.get("keycloak_client_id", "plone")
        client_secret = os.environ.get("keycloak_client_secret", "12345678910")
        issuer = os.environ.get(
            "keycloak_issuer", f"https://keycloak.127.0.0.1.nip.io/realms/{realm}"
        )
        oidc.redirect_uris = get_redirect_uri()
        oidc.client_id = client_id
        oidc.client_secret = client_secret
        oidc.create_groups = True
        oidc.issuer = issuer
        oidc.scope = ("openid", "profile", "email")
        oidc.userinfo_endpoint_method = "GET"

        oidc.add_user_url = os.environ.get(
            "keycloak_add_user_url", "http://localhost/wca/"
        )
        oidc.personal_information_url = os.environ.get(
            "keycloak_personal_information_url", "http://localhost/wca/profile/"
        )
        oidc.change_password_url = os.environ.get(
            "keycloak_change_password_url", "http://localhost/wca/change_password/"
        )

        api.portal.set_registry_record(
            "plone.external_login_url", "acl_users/oidc/login"
        )
        api.portal.set_registry_record(
            "plone.external_logout_url", "acl_users/oidc/logout"
        )

        _set_allowed_groups(oidc)

    else:
        logger.warning("Could not find OIDC plugin, not setting OIDC settings")

    if oidc_sso_apps := get_plugin("oidc_sso_apps"):
        sso_apps_realm = "sso-apps"
        sso_apps_client_id = os.environ.get("SSO_APPS_CLIENT_ID", "imio-apps-plone")
        sso_apps_client_secret = os.environ.get(
            "SSO_APPS_CLIENT_SECRET", "imio-apps-plone-client-secret"
        )
        sso_apps_url = os.environ.get(
            "SSO_APPS_URL", f"https://keycloak.127.0.0.1.nip.io/realms/{sso_apps_realm}"
        )
        sso_apps_url_parsed = urlparse(sso_apps_url)
        sso_apps_issuer = f"{sso_apps_url_parsed.scheme}://{sso_apps_url_parsed.netloc}{'/'.join(sso_apps_url_parsed.path.split('/')[:3])}"
        oidc_sso_apps.client_id = sso_apps_client_id
        oidc_sso_apps.client_secret = sso_apps_client_secret
        oidc_sso_apps.issuer = sso_apps_issuer
        oidc_sso_apps.scope = ("openid", "profile", "email")
        oidc_sso_apps.userinfo_endpoint_method = "GET"
        # no redirect_uris for this plugin, as it is only used for token validation of the apps
        _set_municipality_groups(oidc_sso_apps)

    if os.environ.get("KIMUG_LOG", "false").lower() != "true":
        if (
            api.portal.get_registry_record("pas.plugins.kimug.log", default=None)
            is not None
        ):
            api.portal.set_registry_record("pas.plugins.kimug.log", False)

    try:
        transaction.commit()
        logger.info("OIDC settings set with set_oidc_settings()")
    except ConflictError:
        transaction.abort()
        logger.warning(
            "ConflictError committing OIDC settings: another instance already "
            "committed the same values. Settings are correct; skipping."
        )


def get_admin_access_token(keycloak_url, username, password):
    url = f"{keycloak_url}realms/master/protocol/openid-connect/token"
    payload = {
        "client_id": "admin-cli",
        "username": username,
        "password": password,
        "grant_type": "password",
    }
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    response = requests.post(url=url, headers=headers, data=payload).json()
    if response.get("access_token", None) is None:
        logger.error(f"Error getting access token: {response}")
        # raise Exception("Could not get access token from Keycloak" "")
        return None
    access_token = response["access_token"]
    return access_token


def _get_env_default(value, env_var, default=None):
    """Return value if not None, otherwise return env var or default"""
    return value if value is not None else os.getenv(env_var, default)


def get_client_access_token(
    keycloak_url: str = None,
    realm: str = None,
    client_id: str = None,
    client_secret: str = None,
) -> str | None:
    """Get an access token using client_credentials."""
    keycloak_url = _get_env_default(
        keycloak_url, "keycloak_url", "https://keycloak.127.0.0.1.nip.io/"
    )
    client_id = _get_env_default(client_id, "keycloak_client_id", "plone")
    client_secret = _get_env_default(
        client_secret, "keycloak_client_secret", "12345678910"
    )
    realm = _get_env_default(realm, "keycloak_realm", "plone")

    url = f"{keycloak_url}realms/{realm}/protocol/openid-connect/token"
    payload = {
        "client_id": client_id,
        "client_secret": client_secret,
        "grant_type": "client_credentials",
    }
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    try:
        resp = requests.post(url=url, headers=headers, data=payload, timeout=10)
        if resp.status_code != 200:
            logger.error(
                f"Error getting access token: HTTP {resp.status_code} - {resp.text}"
            )
            return None
        content_type = resp.headers.get("Content-Type", "")
        if not content_type.startswith("application/json"):
            logger.error(
                f"Error getting access token: Unexpected content type {content_type}"
            )
            return None
        response = resp.json()
    except Exception as e:
        logger.error(f"Exception getting access token: {e}")
        return None
    if response.get("access_token", None) is None:
        logger.error(f"Error getting access token: {response}")
        return None
    access_token = response["access_token"]
    return access_token


def get_plugin(pluginid="oidc"):
    """Get the OIDC plugin."""
    pas = api.portal.get_tool("acl_users")
    try:
        plugin = pas[pluginid]
    except (KeyError, AttributeError):
        logger.warning("Could not find OIDC plugin with get_plugin().")
        return None
    return plugin


# Per-application migration behaviour, keyed on the `application_id` env var.
# `extra_realms`: additional Keycloak realms to fetch users from (besides the
# primary `keycloak_realm`). `clean_authentic`: whether to run the legacy
# pas.plugins.imio / `authentic` cleanup after migration.
DEFAULT_APP_MIGRATION = {"extra_realms": [], "clean_authentic": False}

APP_MIGRATION_CONFIG = {
    "iA.Smartweb": {"extra_realms": ["imio"], "clean_authentic": True},
    "iA.Bibliotheca": {"extra_realms": [], "clean_authentic": False},
}


def get_app_migration_config():
    """Return the migration config for the current `application_id`."""
    app_id = os.environ.get("application_id", "iA.Smartweb")
    return APP_MIGRATION_CONFIG.get(app_id, DEFAULT_APP_MIGRATION)


def _get_keycloak_admin_token():
    """Get an admin access token from the keycloak_admin_* env vars."""
    return get_admin_access_token(
        os.environ.get("keycloak_url"),
        os.environ.get("keycloak_admin_user"),
        os.environ.get("keycloak_admin_password"),
    )


def _fetch_realm_users(realm, max_results=None, raise_on_error=False):
    """Fetch raw user dicts from a Keycloak realm via the admin API.

    Returns Keycloak's user list, or [] on failure unless raise_on_error is set.
    """
    access_token = _get_keycloak_admin_token()
    if not access_token:
        logger.error("Could not get access token from Keycloak")
        return []
    keycloak_url = os.environ.get("keycloak_url")
    url = f"{keycloak_url}admin/realms/{realm}/users"
    if max_results is not None:
        url = f"{url}?max={max_results}"
    headers = {"Authorization": "Bearer " + access_token}
    response = requests.get(url=url, headers=headers, timeout=30)
    if response.status_code == 200:
        return response.json()
    if raise_on_error:
        logger.error(
            f"Error getting users from Keycloak realm {realm}: {response.json()}"
        )
        raise Exception(f"Could not get users from Keycloak realm {realm}")
    return []


def get_keycloak_users():
    """Get all keycloak users from the primary realm plus configured extra realms."""
    realm = os.environ.get("keycloak_realm", None)
    kc_users = _fetch_realm_users(realm, max_results=100000, raise_on_error=True)
    for extra_realm in get_app_migration_config()["extra_realms"]:
        kc_users.extend(get_realm_users(extra_realm))
    logger.info(f"Users from Keycloak: {len(kc_users)}")
    return kc_users


def get_realm_users(realm):
    """Get users from a secondary Keycloak realm (with a null Plone id)."""
    kc_users = _fetch_realm_users(realm)
    logger.info(f"Users from Keycloak {realm} realm: {len(kc_users)}")
    return [dict(user, id=None) for user in kc_users]


def create_keycloak_user(email, first_name, last_name):
    """Create a Keycloak user."""
    realm = os.environ.get("keycloak_realm", None)
    keycloak_url = os.environ.get("keycloak_url")
    access_token = _get_keycloak_admin_token()
    if not access_token:
        logger.error("Could not get access token from Keycloak")
        return None

    url = f"{keycloak_url}admin/realms/{realm}/users"
    headers = {
        "Authorization": "Bearer " + access_token,
        "Content-Type": "application/json",
    }
    payload = {
        "email": email,
        "firstName": first_name,
        "lastName": last_name,
        "enabled": True,
    }
    # Check if the user already exists in the realm
    params = {"email": email}
    check_response = requests.get(
        url, headers={"Authorization": "Bearer " + access_token}, params=params
    )
    if check_response.status_code == 200 and check_response.json():
        logger.info(f"User with email {email} already exists in Keycloak realm {realm}")
        return check_response.json()[0].get("id")

    response = requests.post(url=url, headers=headers, json=payload)
    if response.status_code == 201:
        user_id = response.headers.get("Location").split("/")[-1]
        logger.info(f"User create with email: {email}, id: {user_id}")
        return user_id
    else:
        logger.error(f"Error creating user: {response.json()}")
        return None


def migrate_plone_user_id_to_keycloak_user_id(plone_users, keycloak_users):
    """Migrate keycloak user id to plone user id."""
    disable_authentication_plugins()
    len_plone_users = len(plone_users)
    len_keycloak_users = len(keycloak_users)
    user_migrated = 0
    user_to_delete = []
    old_users = {
        plone_user.getProperty("email"): plone_user.id for plone_user in plone_users
    }

    old_users = defaultdict(list)
    for plone_user in plone_users:
        old_users[plone_user.getProperty("email")].append(plone_user.id)
    list_local_roles = get_list_local_roles()
    try:
        for keycloak_user in keycloak_users:
            plone_users = old_users.get(keycloak_user["email"], [])
            for plone_user in plone_users:
                # __import__("ipdb").set_trace()
                if plone_user is not None and plone_user != keycloak_user["id"]:
                    start = time.time()
                    # plone_user.id = keycloak_user["id"]
                    # save user to pas_plugins.oidc
                    if not keycloak_user["id"]:
                        keycloak_user["id"] = create_keycloak_user(
                            keycloak_user["email"],
                            keycloak_user["firstName"],
                            keycloak_user["lastName"],
                        )
                    if keycloak_user["id"] == plone_user:
                        logger.info(f"User {keycloak_user['email']} already migrated")
                        continue
                    oidc = get_plugin()
                    new_user = oidc._create_user(keycloak_user["id"])

                    # check if new_user exists, it not get user with id
                    if new_user is None:
                        try:
                            new_user = api.user.get(userid=keycloak_user["id"])
                        except Exception as e:
                            logger.debug(f"Error getting user by email: {e}")
                            continue
                    creation = time.time()
                    logging.info(f"time for creation: {creation - start:.4f} secondes")

                    # get roles and groups
                    membership = api.portal.get_tool("portal_membership")
                    member = membership.getMemberById(plone_user)
                    old_roles = member and member.getRoles() or []
                    if "Authenticated" in old_roles:
                        old_roles.remove("Authenticated")
                    if "Anonymous" in old_roles:
                        old_roles.remove("Anonymous")
                    old_groups = (
                        member and api.group.get_groups(username=plone_user) or []
                    )
                    old_group_ids = [group.id for group in old_groups]
                    if "AuthenticatedUsers" in old_group_ids:
                        old_group_ids.remove("AuthenticatedUsers")

                    userinfo = {
                        "username": keycloak_user["email"],
                        "email": keycloak_user["email"],
                        "given_name": keycloak_user["firstName"],
                        "family_name": keycloak_user["lastName"],
                    }
                    try:
                        oidc._update_user(new_user, userinfo, first_login=True)
                    except Exception as e:
                        logger.error(
                            f"Not able to update user {keycloak_user['email']}, {e}"
                        )
                        continue
                    update = time.time()
                    logging.info(
                        f"time for updating user: {update - creation:.4f} secondes"
                    )
                    # update owner
                    logger.info(f"Update owner of {keycloak_user['email']}")
                    update_owner(plone_user, keycloak_user["id"], list_local_roles)
                    owner = time.time()
                    logging.info(f"time for owner user: {owner - update:.4f} secondes")
                    # remove user from source_users or from pas_plugins.authentic
                    # api.user.delete(username=plone_user)
                    user_to_delete.append(plone_user)
                    delete = time.time()
                    logging.info(f"time for delete user: {delete - owner:.4f} secondes")
                    # set old roles to user
                    api.user.grant_roles(username=keycloak_user["id"], roles=old_roles)
                    for group in old_group_ids:
                        api.group.add_user(
                            groupname=group, username=keycloak_user["id"]
                        )
                    logger.info(
                        f"User {plone_user} migrated to Keycloak user {keycloak_user['id']} with email {keycloak_user['email']}"
                    )
                    roles = time.time()
                    logging.info(f"time for roles: {roles - delete:.4f} secondes")
                    # if user_migrated % 10 == 0 and user_migrated != 0:
                    #     start_trans = time.time()
                    transaction.commit()
                    trans = time.time()
                    logging.info(f"time for commit trans: {trans - roles:.4f} secondes")
                    user_migrated += 1
                    logger.info(
                        f"User {user_migrated}/{len_plone_users}  (keycloak: {len_keycloak_users})"
                    )
                    end = time.time()
                    logging.info(f"time for one user: {end - start:.4f} secondes")

        delete_all = time.time()
        portal_membership = api.portal.get_tool("portal_membership")
        portal_membership.deleteMembers(user_to_delete)
        transaction.commit()
        delete_all_end = time.time()
        logging.info(
            f"time delete all users: {delete_all_end - delete_all:.4f} secondes"
        )
    except Exception as e:
        logger.error(f"Error migrating users: {e}")
    finally:
        enable_authentication_plugins()


def run_user_migration(context):
    """Migrate existing Plone users to Keycloak, app-agnostically.

    Behaviour is driven by the `application_id` env var (see
    APP_MIGRATION_CONFIG): which extra Keycloak realms to pull users from and
    whether to clean up the legacy `authentic` plugin afterwards.
    """
    application_id = os.environ.get("application_id", "iA.Smartweb")
    keycloak_realm = os.environ.get("keycloak_realm", "")
    logger.info(
        f"run_user_migration starting (application_id={application_id}, "
        f"keycloak_realm={keycloak_realm!r})"
    )
    if not varenvs_exist():
        logger.info("Required environment variables missing; aborting migration.")
        return
    if not realm_exists(keycloak_realm):
        logger.error(f"Keycloak realm '{keycloak_realm}' does not exist.")
        return
    cfg = get_app_migration_config()
    logger.info(f"Migration config: {cfg}")
    kc_users = get_keycloak_users()
    plone_users = api.user.get_users()
    logger.info(
        f"Migrating {len(plone_users)} Plone users against {len(kc_users)} "
        f"Keycloak users."
    )
    migrate_plone_user_id_to_keycloak_user_id(plone_users, kc_users)
    logger.info("migrate_plone_user_id_to_keycloak_user_id finished.")
    if cfg["clean_authentic"]:
        logger.info("Cleaning up legacy authentic users.")
        clean_authentic_users()
    else:
        logger.info("Skipping authentic users cleanup (not enabled for this app).")
    logger.info("run_user_migration finished.")


def update_owner(plone_user_id, keycloak_user_id, list_local_roles):
    """Update the owner of the object."""
    # get all objects owned by plone_user_id
    catalog = api.portal.get_tool("portal_catalog")
    brains = catalog(
        {
            "Creator": plone_user_id,
        }
    )
    logger.info(
        f"Updating ownership for {len(brains)} objects owned by {plone_user_id} to {keycloak_user_id}"
    )
    for brain in brains:
        try:
            obj = brain.getObject()
        except Exception as e:
            logger.error(f"Error getting object for brain {brain}: {e}")
            continue
        old_modification_date = obj.ModificationDate()
        _change_ownership(obj, plone_user_id, keycloak_user_id)
        obj.reindexObject()
        obj.setModificationDate(old_modification_date)
        obj.reindexObject(idxs=["modified"])

    for obj_with_localrole_ in list_local_roles:
        old_modification_date = obj_with_localrole_.ModificationDate()
        _change_local_roles(obj_with_localrole_, plone_user_id, keycloak_user_id)
        obj_with_localrole_.reindexObject()
        obj_with_localrole_.setModificationDate(old_modification_date)
        obj_with_localrole_.reindexObject(idxs=["modified"])


def _change_ownership(obj, old_creator, new_owner):
    """Change object ownership"""

    # Change object ownership
    acl_users = api.portal.get_tool("acl_users")
    membership = api.portal.get_tool("portal_membership")
    user = acl_users.getUserById(new_owner)

    if user is None:
        user = membership.getMemberById(new_owner)
        if user is None:
            raise KeyError("Only retrievable users in this site can be made owners.")

    obj.changeOwnership(user)

    creators = list(obj.listCreators())
    if old_creator in creators:
        creators.remove(old_creator)
    if new_owner in creators:
        # Don't add same creator twice, but move to front
        del creators[creators.index(new_owner)]
    obj.setCreators([new_owner] + creators)

    # remove old owners
    roles = list(obj.get_local_roles_for_userid(old_creator))
    if "Owner" in roles:
        roles.remove("Owner")
    if roles:
        obj.manage_setLocalRoles(old_creator, roles)
    else:
        obj.manage_delLocalRoles([old_creator])

    roles = list(obj.get_local_roles_for_userid(new_owner))
    if "Owner" not in roles:
        roles.append("Owner")
        obj.manage_setLocalRoles(new_owner, roles)


def _change_local_roles(obj, old_creator, new_owner):
    # localroles = list(obj.get_local_roles_for_userid(old_creator))
    obj_url = obj.absolute_url()
    if getattr(aq_base(obj), "__ac_local_roles__", None) is not None:
        localroles = obj.__ac_local_roles__
        if old_creator in list(localroles.keys()):
            roles = localroles[old_creator]
            if new_owner != old_creator:
                obj.manage_delLocalRoles([old_creator])
                obj.manage_setLocalRoles(userid=new_owner, roles=roles)
                # obj.reindexObject()
                logger.info(f"Migrated userids in local roles on {obj_url}")


def clean_authentic_users():
    """Clean up the pas_plugins.authentic users."""
    acl_users = api.portal.get_tool("acl_users")
    authentic = acl_users.get("authentic", None)
    user_to_delete = []
    if authentic is None:
        logger.warning("No authentic plugin.")
        return
    for user in authentic.getUsers():
        username = api.user.get(user.getId()).getUserName()
        if "iateleservices" not in username:
            try:
                # admin_user = api.user.get(username="admin")
                update_owner(user.getId(), "admin", [])
                user_to_delete.append(user.getId())
            except KeyError:
                user_to_delete.append(user.getId())
                # user does not exist in Plone, remove from authentic users
                logger.info(
                    f"Removed {user.getProperty('email')} from authentic users."
                )
    portal_membership = api.portal.get_tool("portal_membership")
    portal_membership.deleteMembers(user_to_delete)
    transaction.commit()


def remove_authentic_plugin():
    """Remove the authentic plugin."""

    portal_setup = api.portal.get_tool("portal_setup")
    profile_id = "pas.plugins.imio:uninstall"
    if portal_setup.profileExists(profile_id):
        portal_setup.runAllImportStepsFromProfile(f"profile-{profile_id}")
    else:
        logger.info("pas.plugins.imio uninstall profile not available; skipping.")

    acl_users = api.portal.get_tool("acl_users")
    if "authentic" in acl_users.objectIds():
        acl_users.manage_delObjects(["authentic"])
        logger.info("Removed authentic plugin from acl_users.")
    else:
        logger.warning("No authentic plugin to remove.")

    # reset login and logout URLs because they are set by the authentic uninstall
    api.portal.set_registry_record("plone.external_login_url", "acl_users/oidc/login")
    api.portal.set_registry_record("plone.external_logout_url", "acl_users/oidc/logout")


def disable_authentication_plugins() -> list[str]:
    """Disable all authentication plugins that are enabled."""
    acl_users = api.portal.get_tool("acl_users")
    site = api.portal.get()
    annotations = IAnnotations(site)
    plugins = acl_users.plugins.getAllPlugins(plugin_type="IAuthenticationPlugin")
    disabled_plugins = []
    for plugin in plugins.get("active", ()):
        acl_users.plugins.deactivatePlugin(IAuthenticationPlugin, plugin)
        disabled_plugins.append(plugin)
        logger.info(f"Disabled authentication plugin: {plugin}")
    annotations.setdefault("pas.plugins.kimug.disabled_plugins", []).extend(
        disabled_plugins
    )
    return disabled_plugins


def enable_authentication_plugins() -> None:
    """Enable authentication plugins that were previously disabled with disable_authentication_plugins."""
    site = api.portal.get()
    annotations = IAnnotations(site)
    disabled_plugins = annotations.get("pas.plugins.kimug.disabled_plugins", ()).copy()
    acl_users = api.portal.get_tool("acl_users")
    for plugin in disabled_plugins:
        acl_users.plugins.activatePlugin(IAuthenticationPlugin, plugin)
        annotations["pas.plugins.kimug.disabled_plugins"].remove(plugin)
        logger.info(f"Enabled authentication plugin: {plugin}")


def realm_exists(realm: str) -> bool:
    """Check that a Keycloak realm exists and the admin token can manage it.

    Uses the public, unauthenticated HEAD on /realms/{realm} for existence
    (tiny cached endpoint, no RealmRepresentation rebuild) followed by a GET on
    /admin/realms/{realm}/users/count to confirm effective admin access with a
    minimal integer payload.
    """
    keycloak_url = os.environ.get("keycloak_url")

    # HEAD on the public realm endpoint: existence check, no auth, cached,
    # minimal payload (no admin RealmRepresentation involved).
    realm_url = f"{keycloak_url}realms/{realm}"
    head_response = requests.head(url=realm_url, timeout=10, allow_redirects=True)
    if head_response.status_code != 200:
        logger.error(
            f"Realm '{realm}' does not exist: HEAD {realm_url} returned "
            f"HTTP {head_response.status_code}"
        )
        return False

    access_token = _get_keycloak_admin_token()
    if not access_token:
        logger.error("Could not get access token from Keycloak")
        return False

    # users/count: confirm effective admin access with a minimal payload.
    headers = {"Authorization": "Bearer " + access_token}
    count_url = f"{keycloak_url}admin/realms/{realm}/users/count"
    count_response = requests.get(url=count_url, headers=headers, timeout=10)
    if count_response.status_code != 200:
        logger.error(
            f"No admin access to realm '{realm}': GET {count_url} returned "
            f"HTTP {count_response.status_code}"
        )
        return False

    return True


def _check_redirect_uris(client_id: str, access_token: str) -> bool:
    """Check if the redirect_uris set in Keycloak match the ones set in the OIDC plugin."""
    oidc = get_plugin("oidc")
    keycloak_url = _get_env_default(
        None, "keycloak_url", "https://keycloak.127.0.0.1.nip.io/"
    )
    realm = _get_env_default(None, "keycloak_realm", "plone")
    url = f"{keycloak_url}admin/realms/{realm}/clients?clientId={client_id}"
    headers = {"Authorization": "Bearer " + access_token}
    response = requests.get(url=url, headers=headers, timeout=10)
    if response.status_code != 200 or not response.json():
        logger.error(
            f"Error getting client from Keycloak: HTTP {response.status_code} - {response.text}"
        )
        return False
    client = response.json()[0]
    redirect_uris = client.get("redirectUris", [])
    if not redirect_uris:
        logger.error("No redirect_uris found for client")
        return False
    # Keycloak resolves a relative redirect URI against the client's root URL,
    # or against its own URL when the client has none.
    root_url = client.get("rootUrl") or keycloak_url.rstrip("/")
    for redirect_uri in redirect_uris:
        if redirect_uri.startswith("/"):
            redirect_uri = f"{root_url}{redirect_uri}"
        if redirect_uri.endswith("/*"):
            redirect_uri = redirect_uri[:-2]
        for oidc_redirect_uri in oidc.redirect_uris:
            if oidc_redirect_uri.startswith(redirect_uri):
                logger.info("Redirect URI in OIDC settings found in Keycloak")
                return True
    return False


def check_keycloak_settings(plugin="oidc") -> bool:
    """Check if we can get an access token with the OIDC settings.
    And if the redirect_uris set in Keycloak match the ones set in the OIDC plugin.
    """

    oidc = get_plugin(plugin)
    if not oidc:
        logger.error(f"OIDC plugin {plugin} not found")
        return False
    issuer = oidc.issuer
    if not issuer:
        logger.error(f"OIDC issuer not set for plugin {plugin}")
        return False
    realm = [item for item in issuer.split("/") if item][-1]
    issuer_parsed = urlparse(issuer)
    if not issuer_parsed.scheme or not issuer_parsed.netloc:
        logger.error(f"OIDC issuer is not a valid URL for plugin {plugin}")
        return False
    keycloak_url = f"{issuer_parsed.scheme}://{issuer_parsed.netloc}/"
    client_id = oidc.client_id
    client_secret = oidc.client_secret
    if not client_id or not client_secret:
        logger.error(f"OIDC client_id or client_secret not set for plugin {plugin}")
        return False
    access_token = get_client_access_token(
        keycloak_url, realm, client_id, client_secret
    )
    if access_token is None:
        logger.error(
            f"Could not get access token from Keycloak with OIDC settings for plugin {plugin}"
        )
        return False
    if oidc.redirect_uris:
        if _check_redirect_uris(client_id, access_token) is False:
            logger.error(
                f"Redirect URIs in Keycloak do not match OIDC settings for plugin {plugin}"
            )
            return False
    return True


def varenvs_exist() -> bool:
    """Check if all required environment variables are set."""
    required_vars = [
        "application_id",
        "keycloak_admin_user",
        "keycloak_admin_password",
        "keycloak_url",
        "keycloak_client_id",
        "keycloak_client_secret",
        "keycloak_issuer",
        "keycloak_realm",
    ]
    missing_vars = [var for var in required_vars if not os.environ.get(var)]
    if missing_vars:
        logger.error(f"Missing environment variables: {', '.join(missing_vars)}")
        return False
    return True


def get_objects_from_catalog():
    catalog = api.portal.get_tool("portal_catalog")
    brains = catalog(sort_on="path")
    objects = []
    for brain in brains:
        try:
            obj = brain.getObject()
            objects.append(obj)
        except Exception as e:
            logger.info(f"Error getting object from brain {brain}: {e}")
            continue
    objects.insert(0, api.portal.get())
    return objects


def get_list_local_roles():
    avoided_roles = ["Owner"]
    acl = api.portal.get_tool("acl_users")
    objects = get_objects_from_catalog()
    olr = []
    for ob in objects:
        for username, roles, userType, userid in acl._getLocalRolesForDisplay(ob):
            roles = [role for role in roles if role not in avoided_roles]
            if roles:
                if ob not in olr:
                    olr.append(ob)
    return olr


def get_keycloak_users_from_oidc():
    """Get Keycloak users using client credentials authentication.

    Returns a list of dictionaries containing username and email for each user.
    Uses keycloak_client_id and keycloak_client_secret environment variables.
    """
    realm = os.environ.get("keycloak_realm", "plone")
    keycloak_url = os.environ.get("keycloak_url")

    if not keycloak_url:
        logger.error("Missing keycloak_url environment variable")
        return []

    # Get access token using client credentials
    access_token = get_client_access_token()
    if not access_token:
        logger.error("Could not get client access token from Keycloak")
        return []

    # Fetch users from Keycloak
    # Get all users from the "iA.Smartweb" group in the realm
    oidc = get_plugin("oidc")
    group_names = oidc.allowed_groups
    # group_name = "iA.Smartweb"
    group_url = f"{keycloak_url}admin/realms/{realm}/groups"
    group_response = requests.get(
        url=group_url, headers={"Authorization": f"Bearer {access_token}"}, timeout=30
    )
    group_response.raise_for_status()
    groups = group_response.json()
    group_ids = []
    for group in groups:
        if group.get("name") in group_names:
            group_ids.append(group.get("id"))
    if not group_ids:
        logger.error(f"Groups '{group_names}' not found in Keycloak realm '{realm}'")
        return []

    users = {}
    headers = {"Authorization": f"Bearer {access_token}"}
    for group_id in group_ids:
        url = f"{keycloak_url}admin/realms/{realm}/groups/{group_id}/members?max=100000"
        try:
            response = requests.get(url=url, headers=headers, timeout=30)
            response.raise_for_status()
            users_data = response.json()

            # Extract username and email from each user
            for user in users_data:
                user_info = {
                    "username": user.get("username", ""),
                    "email": user.get("email", ""),
                    "keycloak_id": user.get("id", ""),
                    "firstName": user.get("firstName", ""),
                    "lastName": user.get("lastName", ""),
                }
                # Only include users that have both username and email
                if user_info["username"] and user_info["email"]:
                    # A user can be a member of several groups
                    users[user_info["keycloak_id"]] = user_info

        except requests.exceptions.RequestException as e:
            logger.error(f"Error fetching users from Keycloak: {e}")
            return []
        except ValueError as e:
            logger.error(f"Error parsing users response: {e}")
            return []

    logger.info(f"Retrieved {len(users)} users from Keycloak realm '{realm}'")
    return list(users.values())


def get_keycloak_users_from_oidc_sso_apps(timeout: int = 30):
    """Get Keycloak users from SSO apps."""
    oidc_sso_apps = get_plugin("oidc_sso_apps")
    if not oidc_sso_apps:
        logger.error("OIDC SSO Apps plugin not found")
        return []
    realm = os.environ.get("SSO_APPS_REALM", "sso-apps")
    issuer = oidc_sso_apps.issuer
    if not issuer:
        logger.error("OIDC SSO Apps issuer not set")
        return []
    issuer_parsed = urlparse(issuer)
    if not issuer_parsed.scheme or not issuer_parsed.netloc:
        logger.error("OIDC SSO Apps issuer is not a valid URL")
        return []

    keycloak_url = f"{issuer_parsed.scheme}://{issuer_parsed.netloc}/"
    client_id = oidc_sso_apps.client_id
    client_secret = oidc_sso_apps.client_secret
    access_token = get_client_access_token(
        keycloak_url, realm, client_id, client_secret
    )
    if access_token is None:
        logger.error(
            "Could not get access token from Keycloak with OIDC settings for sso-apps plugin"
        )
        return []

    group_url = f"{keycloak_url}admin/realms/{realm}/groups"
    group_response = requests.get(
        url=group_url,
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=timeout,
    )
    group_response.raise_for_status()

    groups = group_response.json()
    access_group = os.environ.get("SSO_APPS_ACCESS_GROUP", "access_imio-apps-kimug")
    group_id = None
    for group in groups:
        if group.get("name") == access_group:
            group_id = group.get("id")
            break

    # Optionally restrict to users who are also members of an organisation-specific
    # Municipality group (e.g. "pl_belleville_ac"). The list is stored as a plugin
    # property (set from SSO_APPS_MUNICIPALITY_GROUPS at startup, editable in the
    # control panel). An empty list means no filtering.
    municipality_group_names = list(oidc_sso_apps.municipality_groups or [])

    url = f"{keycloak_url}admin/realms/{realm}/groups/{group_id}/members?max=100000"
    users = []
    headers = {"Authorization": f"Bearer {access_token}"}
    try:
        # When Municipality groups are configured, build the set of keycloak ids that belong
        # to at least one of them; only those users will be imported.
        municipality_member_ids = None  # None => no PL filtering
        if municipality_group_names:
            municipality_group_ids = [
                g["id"] for g in groups if g.get("name") in municipality_group_names
            ]
            if not municipality_group_ids:
                logger.error(
                    f"Municipality groups {municipality_group_names} not found in Keycloak realm '{realm}'"
                )
                return []
            municipality_member_ids = set()
            for municipality_group_id in municipality_group_ids:
                municipality_url = (
                    f"{keycloak_url}admin/realms/{realm}/groups/"
                    f"{municipality_group_id}/members?max=100000"
                )
                municipality_resp = requests.get(
                    url=municipality_url, headers=headers, timeout=timeout
                )
                municipality_resp.raise_for_status()
                for member in municipality_resp.json():
                    if member.get("id"):
                        municipality_member_ids.add(member["id"])

        response = requests.get(url=url, headers=headers, timeout=timeout)
        response.raise_for_status()
        users_data = response.json()

        # Extract username and email from each user
        for user in users_data:
            if (
                municipality_member_ids is not None
                and user.get("id") not in municipality_member_ids
            ):
                continue
            user_info = {
                "username": user.get("username", ""),
                "email": user.get("email", ""),
                "keycloak_id": user.get("id", ""),
                "firstName": user.get("firstName", ""),
                "lastName": user.get("lastName", ""),
            }
            if user_info["username"]:
                if not user_info["email"]:
                    user_info["email"] = f"{user_info['username']}@kimug.be"
                if not user_info["firstName"] and not user_info["lastName"]:
                    user_info["firstName"] = user_info["username"]
                    user_info["lastName"] = "sso-apps"
                users.append(user_info)

        logger.info(f"Retrieved {len(users)} users from Keycloak realm '{realm}'")
        return users
    except requests.exceptions.RequestException as e:
        logger.error(f"Error fetching users from Keycloak: {e}")
        return []
    except ValueError as e:
        logger.error(f"Error parsing users response: {e}")
        return []


def _municipality_from_group_name(name):
    """Return the municipality slug for a Keycloak group named 'pl_<municipality>-<type>'.

    Group names follow the 'pl_<municipality>-<type>' convention, e.g. 'pl_amay-ac',
    'pl_amay-cpas', 'pl_imio-ic-demo-client'. The municipality is the segment between
    the 'pl_' prefix and the first hyphen; everything after the first hyphen is the
    entity type (ac, cpas, ic, prov, zs, ...). Keycloak may return the group as a leaf
    name ('pl_amay-ac') or as a path ('/pl_amay-ac'); both are handled. Returns None for
    groups that do not follow the 'pl_' convention.
    """
    if not name:
        return None
    name = name.lstrip("/")
    if not name.startswith("pl_"):
        return None
    municipality = name[3:].split("-", 1)[0]
    return municipality or None


def get_sso_apps_users_with_municipalities(timeout: int = 30):
    """Get SSO apps users (filtered by access group) with their municipality slugs.

    Builds on get_keycloak_users_from_oidc_sso_apps (which applies the
    SSO_APPS_ACCESS_GROUP / SSO_APPS_MUNICIPALITY_GROUPS filtering) and attaches,
    for each user, the list of municipality slugs derived from their
    'pl_<localite>' Keycloak groups.

    Returns a list of dicts with the same keys as
    get_keycloak_users_from_oidc_sso_apps plus a "municipalities" list, e.g.
    {username, email, keycloak_id, firstName, lastName, municipalities: [...]}.
    Returns [] on any error.
    """
    users = get_keycloak_users_from_oidc_sso_apps(timeout=timeout)
    if not users:
        return []

    oidc_sso_apps = get_plugin("oidc_sso_apps")
    if not oidc_sso_apps:
        logger.error("OIDC SSO Apps plugin not found")
        return []
    issuer = oidc_sso_apps.issuer
    issuer_parsed = urlparse(issuer) if issuer else None
    if not issuer_parsed or not issuer_parsed.scheme or not issuer_parsed.netloc:
        logger.error("OIDC SSO Apps issuer is not a valid URL")
        return []

    realm = os.environ.get("SSO_APPS_REALM", "sso-apps")
    keycloak_url = f"{issuer_parsed.scheme}://{issuer_parsed.netloc}/"
    access_token = get_client_access_token(
        keycloak_url, realm, oidc_sso_apps.client_id, oidc_sso_apps.client_secret
    )
    if access_token is None:
        logger.error(
            "Could not get access token from Keycloak with OIDC settings for sso-apps plugin"
        )
        return []

    headers = {"Authorization": f"Bearer {access_token}"}
    enriched = []
    try:
        for user in users:
            keycloak_id = user.get("keycloak_id")
            municipalities = []
            if keycloak_id:
                groups_url = (
                    f"{keycloak_url}admin/realms/{realm}/users/{keycloak_id}/groups"
                )
                response = requests.get(
                    url=groups_url, headers=headers, timeout=timeout
                )
                response.raise_for_status()
                for group in response.json():
                    municipality = _municipality_from_group_name(group.get("name"))
                    if municipality and municipality not in municipalities:
                        municipalities.append(municipality)
            enriched.append({**user, "municipalities": municipalities})
        logger.info(f"Resolved municipalities for {len(enriched)} sso-apps users")
        return enriched
    except requests.exceptions.RequestException as e:
        logger.error(f"Error fetching user groups from Keycloak: {e}")
        return []
    except ValueError as e:
        logger.error(f"Error parsing user groups response: {e}")
        return []


SSO_APPS_LOCAL_ROLES = ("Contributor", "Editor", "Reviewer", "Reader")


def resolve_sso_apps_userid(user):
    """Return the Plone userid for an sso-apps user, or None if absent in Plone.

    sso-apps users are created with their keycloak_id as the Plone userid
    (see add_keycloak_users_to_plone / oidc._create_user), but resolve via the
    username first so we use whatever id Plone actually stored.
    """
    member = api.user.get(username=user.get("username"))
    if member is not None:
        return member.getId()
    keycloak_id = user.get("keycloak_id")
    if keycloak_id and api.user.get(userid=keycloak_id) is not None:
        return keycloak_id
    return None


def set_sso_apps_local_roles(portal=None, dry_run=False):
    """Grant sso-apps users local roles on their municipality root folder.

    For every Keycloak sso-apps user that holds the configured access group
    (SSO_APPS_ACCESS_GROUP), read their ``pl_<localite>`` groups and, when a
    Plone root object exists with id exactly ``<localite>``, grant the user the
    Contributor/Editor/Reader local roles on that folder.

    The operation is idempotent (roles are merged, never overwritten) and safe
    to re-run. Returns a summary dict with the keys ``granted``, ``no_group``,
    ``no_folder``, ``missing_user`` and ``dry_run``.
    """
    if portal is None:
        portal = api.portal.get()

    users = get_sso_apps_users_with_municipalities()
    logger.info(f"Fetched {len(users)} sso-apps users from Keycloak")
    root_ids = set(portal.objectIds())

    granted = []  # (username, userid, localite)
    no_group = []  # username
    no_folder = []  # (username, localite)
    missing_user = []  # username

    for user in users:
        username = user.get("username")
        userid = resolve_sso_apps_userid(user)
        if userid is None:
            missing_user.append(username)
            logger.warning(f"User '{username}' not found in Plone, skipping")
            continue

        municipalities = user.get("municipalities") or []
        if not municipalities:
            no_group.append(username)
            continue

        for localite in municipalities:
            if localite not in root_ids:
                no_folder.append((username, localite))
                continue
            folder = portal[localite]
            current = set(folder.get_local_roles_for_userid(userid))
            new_roles = sorted(current | set(SSO_APPS_LOCAL_ROLES))
            if not dry_run:
                folder.manage_setLocalRoles(userid, new_roles)
                folder.reindexObjectSecurity()
            granted.append((username, userid, localite))
            logger.info(
                f"{'[dry-run] would grant' if dry_run else 'Granted'} "
                f"{list(SSO_APPS_LOCAL_ROLES)} to '{username}' ({userid}) on /{localite}"
            )

    logger.info("=== sso-apps local roles summary ===")
    logger.info(f"Granted on a folder : {len(granted)}")
    logger.info(f"Users without pl_ group : {len(no_group)} -> {sorted(no_group)}")
    logger.info(
        f"Municipality slugs without matching root folder : {len(no_folder)} -> "
        f"{sorted(no_folder)}"
    )
    logger.info(
        f"Users missing in Plone : {len(missing_user)} -> {sorted(missing_user)}"
    )

    if dry_run:
        logger.info("Dry-run: no changes committed")
    else:
        try:
            transaction.commit()
            logger.info("Transaction committed")
        except ConflictError:
            transaction.abort()
            logger.warning(
                "ConflictError committing sso-apps local roles: another instance "
                "already committed the same values; skipping."
            )

    return {
        "granted": granted,
        "no_group": no_group,
        "no_folder": no_folder,
        "missing_user": missing_user,
        "dry_run": dry_run,
    }


def get_portal_from_zope_app(zope_app, user_id="admin"):
    """Bootstrap a Zope ``bin/instance run`` context and return the Plone site.

    Sets up a request, authenticates as ``user_id`` and locates the first
    Plone site under the Zope application root. Imports are local so this
    runscript-only machinery is not pulled into normal request handling.
    """
    from AccessControl.SecurityManagement import newSecurityManager
    from plone.base.interfaces import IPloneSiteRoot
    from Testing import makerequest
    from zope.globalrequest import setRequest

    zope_app = makerequest.makerequest(zope_app)
    zope_app.REQUEST["PARENTS"] = [zope_app]
    setRequest(zope_app.REQUEST)
    user = zope_app.acl_users.getUser(user_id)
    newSecurityManager(None, user.__of__(zope_app.acl_users))
    portal = None
    for oid in zope_app.objectIds():
        obj = zope_app[oid]
        if IPloneSiteRoot.providedBy(obj):
            portal = obj
            break
    if not portal:
        raise Exception("Can't find portal !")
    setSite(portal)
    return portal


def add_keycloak_users_to_plone(users):
    """Add Keycloak users to Plone if they do not already exist."""
    oidc = get_plugin("oidc")
    users_added = 0

    for user in users:
        username = user.get("username")
        email = user.get("email")
        keycloak_id = user.get("keycloak_id")

        if not username or not email or not keycloak_id:
            logger.warning(f"Skipping user with missing username or email: {user}")
            continue

        existing_user = api.user.get(username=username)
        if existing_user:
            logger.info(f"User '{username}' already exists in Plone. Skipping.")
            continue

        try:
            new_user = oidc._create_user(keycloak_id)
            if new_user is None:
                logger.error(f"Failed to create user '{username}' in OIDC plugin.")
                continue

            userinfo = {
                "username": username,
                "email": email,
                "given_name": user.get("firstName", ""),
                "family_name": user.get("lastName", ""),
            }
            oidc._update_user(new_user, userinfo, first_login=True)
            users_added += 1
            logger.info(f"Added new user '{username}' to Plone.")

        except Exception as e:
            logger.error(f"Error adding user '{username}': {e}")
            continue

    logger.info(f"Total new users added to Plone: {users_added}")
    return users_added


def remove_authentic_users(context=None) -> None:
    """Remove all users from the authentic plugin, except those with 'iateleservices' in their username."""
    acl_users = api.portal.get_tool("acl_users")
    authentic = acl_users.get("authentic", None)
    if authentic is None:
        logger.error("No authentic plugin.")
        return
    portal_membership = api.portal.get_tool("portal_membership")
    users_to_delete = []
    authentic_users = authentic.getUsers()
    for user in authentic_users:
        username = api.user.get(user.getId()).getUserName()
        if "iateleservices" not in username:
            users_to_delete.append(user.getId())
            logger.info(
                f"{user.getProperty('email')} from authentic users will be deleted."
            )
        else:
            logger.info(f"{username} from authentic users will be kept.")
    logger.info(f"Total authentic users to delete: {len(users_to_delete)}")
    logger.info(
        f"Total authentic users kept: {len(authentic_users) - len(users_to_delete)}"
    )
    portal_membership.deleteMembers(users_to_delete, delete_localroles=0)
    transaction.commit()


def _parse_bracketed_env_list(value: str) -> list[str]:
    """Parse a puppet-rendered list env var like '[a, b]' into a list of names.

    Handles the bracketed comma-space form '[a, b]', quoted elements
    '["a", "b"]', and a single bare value 'a'.
    """
    value = value.strip()
    if value.startswith("[") and value.endswith("]"):
        value = value[1:-1]
    return [
        cleaned
        for v in value.split(", ")
        if (cleaned := v.strip().strip('"').strip("'"))
    ]


def _set_allowed_groups(oidc) -> None:
    """Set allowed groups from environment variable."""
    varenv_allowed_groups = os.environ.get("keycloak_allowed_groups", None)

    # epp templates :
    # varenv set by puppet is an unquoted string representation of a list, e.g.
    # "[group1, group2]".
    # erc templates :
    # Puppet may also quote each element, e.g.
    # '["iA.Bibliotheca", "iA.test"]'. A single group without brackets is also
    # accepted, e.g. "group 1". Convert it to a tuple.
    if varenv_allowed_groups is None:
        logger.info("No environment variable for allowed groups set. Not changing.")
        return

    # strip brackets if present
    if varenv_allowed_groups.startswith("[") and varenv_allowed_groups.endswith("]"):
        varenv_allowed_groups = varenv_allowed_groups[1:-1]
    # split by comma-space and strip surrounding quotes/spaces from each element
    groups = tuple(
        group.strip().strip('"').strip("'")
        for group in varenv_allowed_groups.split(", ")
    )
    oidc.allowed_groups = groups
    logger.info(f"Set allowed groups to: {list(groups)}")


def _set_municipality_groups(oidc_sso_apps) -> None:
    """Set municipality groups on the oidc_sso_apps plugin from the
    SSO_APPS_MUNICIPALITY_GROUPS environment variable.

    Same pattern as _set_allowed_groups: the puppet-rendered value is an
    unquoted list like "[group1, group2]"; an unset variable leaves the
    property unchanged. An empty list means "no filtering".
    """
    raw = os.environ.get("SSO_APPS_MUNICIPALITY_GROUPS", None)
    if raw is None:
        logger.info(
            "No environment variable for municipality groups set. Not changing."
        )
        return
    municipality_groups = tuple(_parse_bracketed_env_list(raw))
    oidc_sso_apps.municipality_groups = municipality_groups
    logger.info(f"Set municipality groups to: {list(municipality_groups)}")
