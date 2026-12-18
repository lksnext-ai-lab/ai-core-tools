# IA-Core-Tools Licensing

## Dual Licensing Model

IA-Core-Tools (AICT) is available under a dual licensing model, offering both open source and commercial options to meet different user needs.

## License Options

### 1. Open Source License (AGPL 3.0)

**GNU Affero General Public License v3.0**

- **Free to use** for development and personal use
- **Community contributions** welcome
- **Source code disclosure** required for network use
- **Copyleft obligations** for modifications

**Best for:**
- Open source projects
- Personal use
- Educational purposes
- Community development

### 2. Commercial License

**Proprietary License with Enhanced Rights**

- **Full AICT functionality** without restrictions
- **Commercial use rights** without copyleft obligations
- **Client modification rights** for specific projects
- **Enterprise features** and support
- **No source code disclosure** requirements

**Best for:**
- Commercial projects
- Enterprise deployments
- Client services
- Proprietary software integration

## Key Differences

| Feature | AGPL 3.0 | Commercial License |
|---------|----------|-------------------|
| **Cost** | Free | Paid |
| **Commercial Use** | Restricted | Full rights |
| **Source Disclosure** | Required | Not required |
| **Client Modifications** | Must be open source | Proprietary allowed |
| **Support** | Community | Professional |
| **Warranty** | None | Included |

## Business Model

### For LKS Next Clients:

**Project License (Included):**
- AICT usage for your specific project
- Modification rights for project optimization
- No additional fees for project-related use
- Full ownership of your custom software

**Commercial License (Additional):**
- AICT usage for other projects
- Commercial service provision
- Enterprise features and support
- Ongoing licensing fees

## Why Dual Licensing?

1. **Community Benefits**: Open source development and contributions
2. **Commercial Protection**: Revenue from commercial use
3. **Client Flexibility**: Full value for custom software investment
4. **Business Sustainability**: Ongoing revenue model
5. **Competitive Advantage**: Prevents free commercial competition

## Getting Started

### Open Source Users:
1. Clone the repository
2. Review AGPL 3.0 terms
3. Start developing (comply with license terms)

### Commercial Users:
1. Contact LKS Next for licensing
2. Review commercial license terms
3. Get full AICT functionality and support

## Legal Compliance

- **AGPL 3.0**: Must comply with copyleft obligations
- **Commercial License**: Full commercial rights without restrictions
- **Client Projects**: Clear boundaries between included and additional use

## Support

- **Open Source**: Community support via GitHub issues
- **Commercial**: Professional support and SLA guarantees

## Third-party license exceptions

- **rfc3987 (GPLv3+)**: `poetry.lock` includes it transitively (`tenuo` -> `jsonschema[format]`), but it is **removed at image build** (`pip uninstall` plus an assertion in `backend/Dockerfile` and `backend/Dockerfile.test`), so it is not distributed. `jsonschema` uses the non-GPL `format-nongpl` extra (`rfc3987-syntax`, MIT) for URI/IRI format checks instead. Do not install from the lock outside the Docker build for distribution purposes without removing it.
- **tenuo (Apache-2.0)**: tool authorization via signed warrants; compatible with both licenses.
- **fqdn (MPL-2.0)**: used unmodified (pulled by `jsonschema[format]`); file-level copyleft does not affect this project's code.

---

*For licensing inquiries, contact LKS Next at [contact information]*
