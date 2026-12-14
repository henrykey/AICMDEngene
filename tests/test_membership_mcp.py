"""
Tests for the Membership MCP server.
"""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from src.mcp_servers.membership_mcp import MembershipMCPServer
from src.mcp import ToolResult


@pytest.mark.asyncio
class TestMembershipMCPServer:
    """Tests for Membership MCP server."""

    def setup_method(self):
        """Set up test fixtures."""
        self.mcp = MembershipMCPServer(tenant_id=1)

    async def test_initialization(self):
        """Test MCP server initialization."""
        assert self.mcp.name == "membership"
        assert self.mcp.version == "2.0"
        assert self.mcp.tenant_id == 1
        assert len(self.mcp.get_tools()) >= 16

    async def test_list_members_tool_registered(self):
        """Test that list_members tool is registered."""
        assert self.mcp.has_tool("list_members")
        tool = self.mcp.get_tool("list_members")
        assert tool.name == "list_members"

    async def test_get_member_tool_registered(self):
        """Test that get_member tool is registered."""
        assert self.mcp.has_tool("get_member")
        tool = self.mcp.get_tool("get_member")
        assert tool.name == "get_member"

    async def test_get_member_id_tool_registered(self):
        """Test that get_member_id tool is registered."""
        assert self.mcp.has_tool("get_member_id")
        tool = self.mcp.get_tool("get_member_id")
        assert tool.name == "get_member_id"

    async def test_lookup_role_tool_registered(self):
        """Test that lookup_role tool is registered."""
        assert self.mcp.has_tool("lookup_role")

    async def test_lookup_resource_tool_registered(self):
        """Test that lookup_resource tool is registered."""
        assert self.mcp.has_tool("lookup_resource")

    async def test_get_subject_permissions_tool_registered(self):
        """Test that get_subject_permissions tool is registered."""
        assert self.mcp.has_tool("get_subject_permissions")

    async def test_get_member_effective_permissions_tool_registered(self):
        """Test that get_member_effective_permissions tool is registered."""
        assert self.mcp.has_tool("get_member_effective_permissions")

    async def test_create_resource_tool_registered(self):
        """Test that create_resource tool is registered."""
        assert self.mcp.has_tool("create_resource")

    async def test_create_member_tool_registered(self):
        """Test that create_member tool is registered."""
        assert self.mcp.has_tool("create_member")
        tool = self.mcp.get_tool("create_member")
        assert tool.name == "create_member"

    async def test_update_member_tool_registered(self):
        """Test that update_member tool is registered."""
        assert self.mcp.has_tool("update_member")

    async def test_delete_member_tool_registered(self):
        """Test that delete_member tool is registered."""
        assert self.mcp.has_tool("delete_member")

    async def test_list_roles_tool_registered(self):
        """Test that list_roles tool is registered."""
        assert self.mcp.has_tool("list_roles")

    async def test_assign_role_tool_registered(self):
        """Test that assign_role tool is registered."""
        assert self.mcp.has_tool("assign_role")

    @patch('src.services.http_client.HTTPClient.execute')
    async def test_list_members_success(self, mock_execute):
        """Test successful list_members call."""
        mock_execute.return_value = {
            "members": [
                {"id": "1", "username": "user1", "email": "user1@example.com"},
                {"id": "2", "username": "user2", "email": "user2@example.com"}
            ],
            "total": 2,
            "page": 1,
            "limit": 10
        }
        mock_execute.return_value = {
            "members": [
                {"id": "1", "username": "user1"},
                {"id": "2", "username": "user2"}
            ]
        }

        result = await self.mcp.execute_tool("list_members", page=1, limit=10, auth_token="test_token", tenant_id=1)

        assert result.is_error is False
        assert "2 members" in result.content
        assert len(result.data.get("members", [])) == 2

    @patch('src.services.http_client.HTTPClient.execute')
    async def test_get_member_success(self, mock_execute):
        """Test successful get_member call."""
        mock_execute.return_value = {
            "id": "123",
            "username": "testuser",
            "email": "test@example.com"
        }

        result = await self.mcp.execute_tool("get_member", member_id="123", auth_token="test_token", tenant_id=1)

        assert result.is_error is False
        assert "testuser" in result.content
        assert result.data["id"] == "123"

    @patch('src.services.http_client.HTTPClient.execute')
    async def test_get_member_with_query_success(self, mock_execute):
        """Test get_member resolving member_id from query."""
        mock_execute.side_effect = [
            {
                "data": [
                    {"id": 1, "username": "admin", "fullName": "System Administrator", "email": "admin@joinkey.com"}
                ], "meta": {"total": 1}
            },
            {
                "id": 1,
                "username": "admin",
                "fullName": "System Administrator",
                "email": "admin@joinkey.com",
                "status": "active",
            },
        ]

        result = await self.mcp.execute_tool("get_member", query="admin", auth_token="test_token", tenant_id=1)

        assert result.is_error is False
        assert result.data["resolved_member_id"] == "1"
        assert result.data["resolved_member"]["username"] == "admin"

    async def test_get_member_id_success_from_members_payload(self):
        """Test resolving member id from full member payload."""
        result = await self.mcp.execute_tool(
            "get_member_id",
            query="admin",
            members=[
                {"id": 1, "username": "admin", "fullName": "System Administrator", "email": "admin@joinkey.com"},
                {"id": 2, "username": "user2", "fullName": "User Two", "email": "user2@example.com"},
            ],
        )

        assert result.is_error is False
        assert result.data["member_id"] == 1
        assert result.data["matched_member"]["username"] == "admin"

    async def test_lookup_role_success_from_roles_payload(self):
        """Test resolving role id from full role payload."""
        result = await self.mcp.execute_tool(
            "lookup_role",
            query="System Administrator",
            roles=[
                {"id": 9, "name": "System Administrator", "code": "SYS_ADMIN"},
                {"id": 10, "name": "User", "code": "USER"},
            ],
        )

        assert result.is_error is False
        assert result.data["role_id"] == 9
        assert result.data["matched_role"]["code"] == "SYS_ADMIN"

    async def test_lookup_resource_success_from_resources_payload(self):
        """Test resolving resource id from full resource payload."""
        result = await self.mcp.execute_tool(
            "lookup_resource",
            query="HOST_LOGIN",
            resources=[
                {"id": 101, "system_code": "HOST", "name": "HOST_LOGIN", "type": "function"},
                {"id": 102, "system_code": "HOST", "name": "HOST_VIEW", "type": "function"},
            ],
        )

        assert result.is_error is False
        assert result.data["resource_id"] == 101
        assert result.data["matched_resource"]["name"] == "HOST_LOGIN"

    @patch('src.services.http_client.HTTPClient.execute')
    async def test_create_member_success(self, mock_execute):
        """Test successful create_member call."""
        mock_execute.return_value = {
            "id": "new123",
            "username": "newuser",
            "email": "new@example.com"
        }

        result = await self.mcp.execute_tool(
            "create_member",
            username="newuser",
            email="new@example.com",
            is_virtual=True, agent_type="assistant", owner_member_id=19
        , auth_token="test_token", tenant_id=1)

        assert result.is_error is False
        assert "Created member newuser" in result.content
        assert result.data["id"] == "new123"

    @patch('src.services.http_client.HTTPClient.execute')
    async def test_update_member_success(self, mock_execute):
        """Test successful update_member call."""
        mock_execute.return_value = {
            "id": "123",
            "fullName": "Updated Employee",
            "email": "updated@example.com"
        }

        result = await self.mcp.execute_tool(
            "update_member",
            member_id="123",
            full_name="Updated Employee"
        , auth_token="test_token", tenant_id=1)

        assert result.is_error is False
        assert "Updated member 123" in result.content

    @patch('src.services.http_client.HTTPClient.execute')
    async def test_delete_member_success(self, mock_execute):
        """Test successful delete_member call."""
        mock_execute.return_value = {"success": True}

        result = await self.mcp.execute_tool("delete_member", member_id="123", auth_token="test_token", tenant_id=1)

        assert result.is_error is False
        assert "Deleted member 123" in result.content

    @patch('src.services.http_client.HTTPClient.execute')
    async def test_list_roles_success(self, mock_execute):
        """Test successful list_roles call."""
        mock_execute.return_value = {
            "roles": [
                {"id": "1", "name": "admin"},
                {"id": "2", "name": "user"}
            ]
        }

        result = await self.mcp.execute_tool("list_roles", auth_token="test_token", tenant_id=1)

        assert result.is_error is False
        assert "2 roles" in result.content

    @patch('src.services.http_client.HTTPClient.execute')
    async def test_assign_role_success(self, mock_execute):
        """Test successful assign_role call."""
        mock_execute.return_value = {"success": True}

        result = await self.mcp.execute_tool(
            "assign_role",
            member_id="123",
            role_id="admin"
        , auth_token="test_token", tenant_id=1)

        assert result.is_error is False
        assert "Assigned role admin to member 123" in result.content

    @patch('src.services.http_client.HTTPClient.execute')
    async def test_assign_role_with_queries_success(self, mock_execute):
        """Test assign_role resolving member and role from queries."""
        mock_execute.side_effect = [
            {
                "data": [
                    {"id": 1, "username": "admin", "fullName": "System Administrator"}
                ], "meta": {"total": 1}
            },
            {
                "data": [
                    {"id": 9, "name": "System Administrator", "code": "SYS_ADMIN"}
                ], "meta": {"total": 1}
            },
            {"success": True},
        ]

        result = await self.mcp.execute_tool(
            "assign_role",
            member_query="admin",
            role_query="System Administrator",
            auth_token="test_token",
            tenant_id=1,
        )

        assert result.is_error is False
        assert result.data["member_id"] == "1"
        assert result.data["role_id"] == "9"

    async def test_update_member_no_fields_provided(self):
        """Test update_member with no fields to update."""
        result = await self.mcp.execute_tool("update_member", member_id="123", auth_token="test_token", tenant_id=1)

        assert result.is_error is True
        assert result.error_code == "INVALID_UPDATE"

    @patch('src.services.http_client.HTTPClient.execute')
    async def test_list_members_with_search(self, mock_execute):
        """Test list_members with search parameter."""
        mock_execute.return_value = {
            "members": [
                {"id": "1", "username": "searchuser"}
            ]
        }

        result = await self.mcp.execute_tool(
            "list_members",
            page=1,
            limit=10,
            search="search"
        , auth_token="test_token", tenant_id=1)

        assert result.is_error is False

    @patch('src.services.http_client.HTTPClient.execute')
    async def test_get_org_with_query_success(self, mock_execute):
        """Test get_org resolving org_id from query."""
        mock_execute.side_effect = [
            {
                "data": [
                    {"id": 12, "name": "Engineering", "code": "ENG"}
                ], "meta": {"total": 1}
            },
            {
                "id": 12,
                "name": "Engineering",
                "code": "ENG",
                "type": "dept",
            },
        ]

        result = await self.mcp.execute_tool("get_org", query="Engineering", auth_token="test_token", tenant_id=1)

        assert result.is_error is False
        assert result.data["resolved_org_id"] == "12"
        assert result.data["resolved_org"]["name"] == "Engineering"

    @patch('src.services.http_client.HTTPClient.execute')
    async def test_get_subject_permissions_for_role_success(self, mock_execute):
        """Test get_subject_permissions for role."""
        mock_execute.side_effect = [
            {
                "data": [
                    {"id": 9, "name": "System Administrator", "code": "SYS_ADMIN"}
                ], "meta": {"total": 1}
            },
            [
                {"id": 1001, "code": "HOST_LOGIN", "resource": "host", "action": "login"}
            ],
        ]

        result = await self.mcp.execute_tool(
            "get_subject_permissions",
            subject_type="role",
            query="System Administrator",
            auth_token="test_token",
            tenant_id=1,
        )

        assert result.is_error is False
        assert result.data["subject_type"] == "role"
        assert result.data["subject_id"] == "9"
        assert len(result.data["permissions"]) == 1

    @patch('src.services.http_client.HTTPClient.execute')
    async def test_get_member_effective_permissions_success(self, mock_execute):
        """Test member permission records are returned without effective authorization claims."""
        mock_execute.side_effect = [
            {
                "data": [
                    {"id": 1, "username": "admin", "fullName": "System Administrator"}
                ], "meta": {"total": 1}
            },
            {
                "id": 1,
                "username": "admin",
                "fullName": "System Administrator",
                "status": "active",
            },
            {
                "member_id": 1,
                "direct_permissions": [
                    {"id": 501, "code": "HOST_VIEW", "resource": "host", "action": "view"}
                ],
                "role_permissions": [
                    {
                        "role": {"id": 9, "name": "System Administrator"},
                        "permissions": [
                            {"id": 502, "code": "HOST_LOGIN", "resource": "host", "action": "login"}
                        ],
                    }
                ],
            },
        ]

        result = await self.mcp.execute_tool(
            "get_member_effective_permissions",
            query="admin",
            auth_token="test_token",
            tenant_id=1,
        )

        assert result.is_error is False
        assert result.data["member_id"] == "1"
        assert len(result.data["direct_permissions"]) == 1
        assert result.data["effective_permissions"] is None
        assert result.data["effective_permissions_verified"] is False
        assert len(result.data["role_permissions"]) == 1
        assert mock_execute.await_count == 3
        assert result.data["limitations"]

    @patch('src.services.http_client.HTTPClient.execute')
    async def test_create_resource_success(self, mock_execute):
        """Test successful create_resource call."""
        created = {
            "id": 101,
            "system_code": "HOST",
            "name": "HOST_LOGIN",
            "type": "function",
            "access_mode": "whitelist",
        }

        mock_execute.side_effect = [{'data': [], 'meta': {'total': 0}}, created]

        result = await self.mcp.execute_tool(
            "create_resource",
            system_code="HOST",
            name="HOST_LOGIN",
            type="function",
            auth_token="test_token",
            tenant_id=1,
        )

        assert result.is_error is False
        assert result.data["id"] == 101

    @patch('src.services.http_client.HTTPClient.execute')
    async def test_api_error_handling(self, mock_execute):
        """Test error handling when API call fails."""
        mock_execute.side_effect = Exception("API connection failed")

        result = await self.mcp.execute_tool("list_members", auth_token="test_token", tenant_id=1)

        assert result.is_error is True
        assert result.data["failure"]["kind"] == "unknown"
        assert "API Error" not in result.content
        assert result.error_code == "LIST_MEMBERS_FAILED"

    async def test_mcp_get_info(self):
        """Test getting MCP server information."""
        info = self.mcp.get_info()
        assert info["name"] == "membership"
        assert info["version"] == "2.0"
        assert len(info["tools"]) == len(self.mcp.get_tools())

    async def test_auth_token_in_headers(self):
        """Test that auth token is included in headers."""
        mcp_with_token = MembershipMCPServer(tenant_id=1, auth_token="test-token")
        headers = mcp_with_token._get_headers()

        assert headers["Authorization"] == "Bearer test-token"
        assert headers["X-Tenant-ID"] == "1"

    async def test_tenant_id_in_headers(self):
        """Test that tenant ID is included in headers."""
        headers = self.mcp._get_headers()
        assert headers["X-Tenant-ID"] == "1"

    @patch('src.services.http_client.HTTPClient.execute')
    async def test_auth_token_passed_as_parameter(self, mock_execute):
        """Test that auth_token passed as parameter overrides instance default (simulates frontend flow)."""
        mock_execute.return_value = {"members": []}

        # Create MCP with default token
        mcp_with_default = MembershipMCPServer(tenant_id=1, auth_token="default-token")

        # Execute with different token passed as parameter (simulating frontend Playground execution)
        result = await mcp_with_default.execute_tool(
            "list_members",
            page=1,
            limit=10,
            auth_token="frontend-token",  # Passed from frontend
            tenant_id=2  # Passed from frontend
        )

        # Verify the passed parameters were used, not the defaults
        assert result.is_error is False
        mock_execute.assert_called_once()
        call_kwargs = mock_execute.call_args.kwargs

        # The passed auth_token should override the default
        assert call_kwargs.get('auth_token') == "frontend-token"
        assert call_kwargs.get('tenant_id') == 2

    @patch('src.services.http_client.HTTPClient.execute')
    async def test_list_members_with_frontend_token_flow(self, mock_execute):
        """Test complete frontend flow: execute_tool with passed auth_token and tenant_id."""
        mock_execute.return_value = {
            "members": [
                {"id": "1", "username": "user1", "email": "user1@example.com"},
                {"id": "2", "username": "user2", "email": "user2@example.com"}
            ]
        }

        # Simulate frontend sending token via execute_tool parameters
        result = await self.mcp.execute_tool(
            "list_members",
            page=1,
            limit=10,
            auth_token="frontend-access-token",
            tenant_id=2
        )

        assert result.is_error is False
        assert "2 members" in result.content

        # Verify token was actually used
        call_kwargs = mock_execute.call_args.kwargs
        assert call_kwargs.get('auth_token') == "frontend-access-token"
        assert call_kwargs.get('tenant_id') == 2


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
