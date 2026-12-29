import json
import re

from bs4 import BeautifulSoup as bs
from bs4.element import Tag
from utils.Constants import PageType
from utils.Exceptions import Browser403Error, Browser429Error, InternetDownError, SiteUnavailableError

# Google's ad script (AdSense "ad intents") rewrites the rendered page, and pages are stored as rendered.
# It turns words of the page's own text into links (a.google-anno: an icon, a no-break space, and the word
# in span.google-anno-t) and hangs chips and panels with text of its own next to them (.google-anno-sc,
# .google-anno-sa…, all marked .google-anno-skip): "Ford Parts Online" after "2024 Ford Maverick". Ford,
# 2026-12-29: a chip inside the "My Garage" tile made pages read as another vehicle's.
AD_LINK, AD_WORD, AD_ADDED = "google-anno", "google-anno-t", "google-anno-s"


def without_ad_annotations(soup):
    """soup with its text as the site wrote it: what Google's ad script added is removed, and each word it
    turned into a link is plain text again. Changes soup in place and returns it."""
    for added in soup.find_all(class_=lambda name: bool(name) and name.startswith(AD_ADDED)):
        if not added.decomposed:  # inside one already removed
            added.decompose()
    for link in soup.find_all("a", class_=AD_LINK):
        link.replace_with("".join(word.get_text() for word in link.find_all(class_=AD_WORD)))
    soup.smooth()  # the words back in the text they were cut out of
    return soup


class CachedParser:

    def __init__(self, base_url: str):
        self.parser_lookup: dict[str, CachedPageParser] = {
            PageType.CATEGORIES: CategoryPageParser(base_url),
            PageType.DIAGRAMS: DiagramPageParser(base_url),
            PageType.PART: PartPageParser(base_url)
        }

    def parse_cached_page(self, page_text: str, pageType: str, additional_vars: dict = None, cached: bool = None):

        if pageType in self.parser_lookup:
            parserClass = self.parser_lookup[pageType]
        else:
            raise KeyError(f'Unknown page type provided, please see Constants.PageType for available page types')

        return parserClass.parse(page_text, additional_vars, cached)

    # Pages that mean "the site isn't serving content right now". In Sept 2024 the Mopar site's
    # maintenance page was accepted as a real page, and 3,492 vehicles were recorded as having no parts.
    UNAVAILABLE_MARKERS = ("Service Under Maintenance", "Just a moment...")
    # Cloudflare's block page (IP reputation / firewall rule), unlike its challenge, is not transient:
    # retrying soon digs the hole deeper. Seen 2026-10-11 through a NordVPN exit.
    BLOCKED_MARKERS = ("Attention Required!",)

    @staticmethod
    def _search_text(soup) -> str:
        title = soup.find('title')
        header = soup.find('h1')
        return (title.text if title else '') + ' ' + (header.text if header else '')

    def check_page(self, page_text: str):
        soup = bs(page_text, 'html.parser')
        search_text = self._search_text(soup)
        main_div = soup.find('div', {'class': 'main'})
        if any(m in search_text for m in self.BLOCKED_MARKERS) and not main_div:
            print('blocked by Cloudflare, stopping')
            raise Browser403Error(search_text.strip()[:120])
        if any(m in search_text for m in self.UNAVAILABLE_MARKERS) and not main_div:
            print('site unavailable (maintenance / challenge page), stopping')
            raise SiteUnavailableError(search_text.strip()[:120])
        if "403" in search_text and "forbidden" in search_text.lower() and not main_div:
            print('403 code received, stopping now')
            raise Browser403Error('403 code received')
        if "429" in search_text and 'requests' in search_text.lower() and not main_div:
            print('429 code received')
            raise Browser429Error('429 code received')
        if "No Internet" in search_text and not main_div:
            raise InternetDownError()
        if 'Page Not Found' in search_text:
            return False
        else:
            return True

    def check_cached_page(self, page_text: str):
        soup = bs(page_text, 'html.parser')
        search_text = self._search_text(soup)
        main_div = soup.find('div', {'class': 'main'})
        if any(m in search_text for m in self.UNAVAILABLE_MARKERS + self.BLOCKED_MARKERS) and not main_div:
            return False
        if "403" in search_text and "forbidden" in search_text.lower() and not main_div:
            return False
        if "429" in search_text and 'requests' in search_text.lower() and not main_div:
            return False
        if "No Internet" in search_text and not main_div:
            return False
        if 'Page Not Found' in search_text:
            return False
        else:
            return True


class CachedPageParser:

    base_url: str

    def parse(self, page_text: str, additional_vars: dict, cached: bool):
        pass

class CategoryPageParser(CachedPageParser):

    SUBCATEGORY_LINKS_SELECTOR = 'div.oem-sidebar-categories div.category-parts div.card.parts a'

    def __init__(self, base_url: str):
        self.base_url = base_url
    
    def parse(self, page_text: str, additional_vars = None, cached: bool = None):
        """
        Category Page Parser, returns list of part categories for a car page

        filter page references explanation:
        Category pages contain primary and secondary categories, a primary
        category might be Brakes whereas a secondary category could be Brake Drum.
        The 'Brake' link doesn't actually go anywhere, it just expands the accordion
        to make the 'Brake Drum' option visible. For this reason, primary categories are
        filtered out so we only get navigable? links. The primary and secondary categories
        are parsed later on from the url of the diagram page
        """

        soup = bs(page_text, 'html.parser')

        subcategory_link_objs = soup.select(self.SUBCATEGORY_LINKS_SELECTOR)
        
        # A link without an href, or an absolute one, must not fail the vehicle (2026-12-10 hardening).
        subcategory_links = [x.get('href') or '' for x in subcategory_link_objs]
        # Create dict and filter page references
        subcategory_links = [{'url': x if x.startswith('http') else self.base_url + x, 'done': False}
                             for x in subcategory_links if x and x[0] != '#']

        return subcategory_links

class DiagramPageParser(CachedPageParser):

    PART_CATEGORY_SELECTOR = '.page-bread-crumbs a:nth-of-type(3)'
    
    def __init__(self, base_url):
        self.base_url = base_url

    def parse(self, page_text: str, additional_vars: dict, cached: bool):
        base_car_url = additional_vars['base_car_url']
        category_page_url = additional_vars['category_page_url']
        
        parsed_diagrams = {
            'diagram_page_url': category_page_url,
            'diagrams': [],
            'done': False,
            'skipped': False
        }
        part_list = {}

        soup = without_ad_annotations(bs(page_text, 'html.parser'))

        # Get category name
        sub_cat_link = soup.select_one(self.PART_CATEGORY_SELECTOR)

        # If category name link is missing something's wrong, skip for now
        if not sub_cat_link:
            parsed_diagrams['done'] = True
            parsed_diagrams['skipped'] = True
            return parsed_diagrams, part_list
        
        sub_cat_name = sub_cat_link.text.strip()

        diagram_groups = soup.find_all('div', {'class': 'part-group-container'})

        print('Building diagrams for category: ' + sub_cat_name + ' Cached: ' + str(cached))

        for i, diagram_group in enumerate(diagram_groups):
            related_parts = False
            if i+1 == len(diagram_groups):
                related_parts = self._check_related_parts(diagram_group)

            if related_parts:
                related_parts = self._parse_related_parts(diagram_group)
                for part in related_parts:
                    if part['part_number'] not in part_list:
                        part_list[part['part_number']] = part['url']
            else:
                diagram, group_part_list = self._parse_group_parts(diagram_group, sub_cat_name, base_car_url, category_page_url)
                parsed_diagrams['diagrams'].append(diagram)
                for part in group_part_list:
                    if part['part_number'] not in part_list:
                        part_list[part['part_number']] = part['url']
    
        parsed_diagrams['done'] = True

        return parsed_diagrams, part_list

    def _check_related_parts(self, diagram_group: Tag):
        header = diagram_group.find('h2', {'class': 'related_parts'})
        if not header:
            return False
        return True
            
    def _parse_related_parts(self, diagram_group: Tag):
        related_parts = []
        
        part_rows = diagram_group.select('.all-parts-table-container .catalog-product')

        for row in part_rows:
            part_number_link = row.select_one('.product-details-col .product-partnum a')
            if not part_number_link or not part_number_link.get('href') or not part_number_link.text.strip():
                continue  # a row without a part link (e.g. no longer sold): skip it, not the vehicle
            part_number = part_number_link.text.strip()
            part_link = part_number_link['href']
            related_parts.append({'part_number': part_number, 'url': self.base_url + part_link if self.base_url not in part_link else part_link})

        return related_parts

    def _parse_group_parts(self, diagram_group: Tag, sub_cat_name: str, base_car_url: str, category_page_url: str):
        part_diagram_img = diagram_group.find('img', {'class': 'parts-diagram'})
        part_list = []
        # Lazy-loaded images carry the address in data-src.
        part_diagram_url = (part_diagram_img.get('src') or part_diagram_img.get('data-src')) if part_diagram_img else None

        if not part_diagram_url:
            print('Part diagram not found, skipping')
            return {
                'img': '',
                'img_url': '',
                'alt_text': '',
                'category_name': sub_cat_name,
                'base_car_url': base_car_url,
                'category_link': category_page_url,
                'skipped': True,
                'parts': {}
            }, part_list
        part_diagram_name = self._get_file_name(part_diagram_url)

        diagram = {
            'img': part_diagram_name,
            'img_url': part_diagram_url,
            'alt_text': part_diagram_img.get('alt', ''),
            'category_name': sub_cat_name,
            'base_car_url': base_car_url,
            'category_link': category_page_url,
            'parts': {}
        }

        part_rows = diagram_group.select('.all-parts-table-container .catalog-product')

        unreadable = 0
        for row in part_rows:
            # One odd row (no part link, no reference cell) used to fail the whole vehicle, on every retry
            # from the cached page: skip and count it instead (2026-12-10 hardening).
            reference_cell = row.select_one('.reference-code-col')
            part_num_link = row.select_one('.product-details-col .product-partnum a')
            if not part_num_link or not part_num_link.get('href') or not part_num_link.text.strip():
                unreadable += 1
                continue
            diagram_reference_code = reference_cell.text if reference_cell else ''
            part_num = part_num_link.text.strip()

            if diagram_reference_code in diagram['parts']:
                diagram['parts'][diagram_reference_code].append(part_num)
            else:
                diagram['parts'][diagram_reference_code] = [part_num]
            part_list.append({'part_number': part_num, 'url': self.base_url + part_num_link['href'] if self.base_url not in part_num_link['href'] else part_num_link['href']})

        if unreadable:
            print(f'  skipped {unreadable} part row(s) without a part link in {sub_cat_name}')
        return diagram, part_list

    def _get_file_name(self, url: str):
        return url.split('/')[-1]

class PartPageParser(CachedPageParser):

    PART_NAME_SELECTOR = 'div.product-title-module h1'
    PART_DETAILS_SELECTOR = 'div.product-details-module ul.field-list li'
    PART_FITMENT_SELECTOR = 'table.fitment-table'

    def __init__(self, base_url: str):
        self.base_url = base_url
    
    def parse(self, page_text: str, additional_vars: dict = None, cached: bool = None):

        soup = bs(page_text, 'html.parser')

        product_data = soup.find('script', {'id': 'product_data'})

        parsed_data = None
        if product_data:
            try:
                parsed_data = json.loads(product_data.text)
            except ValueError:
                parsed_data = None  # malformed: recorded as a skipped part below, not a failed vehicle
            if not isinstance(parsed_data, dict):
                print('Part parsing failed, product_data is not a JSON object')
                return {'title': '', 'images': [], 'details': {}, 'fitment': [], 'skipped': True}
        elif soup.find('script', id=re.compile(r'^react-island-props-product_offer')):
            parsed_data = self._parse_react_islands(soup)
        else:
            print('Part parsing failed, no script tag found with id product_data')
            return {
                    'title': '',
                    'images': [],
                    'details': {},
                    'fitment': [],
                    'skipped': True
                }
        
        return parsed_data

    @staticmethod
    def _island(soup, prefix: str) -> dict:
        tag = soup.find('script', id=re.compile(r'^react-island-props-' + prefix))
        try:
            return json.loads(tag.string or tag.text) if tag else {}
        except ValueError:
            return {}

    def _parse_react_islands(self, soup) -> dict:
        """The storefront re-platform (seen 2026-10-11, revolutionparts webstore v0.451) moved product
        data from <script id="product_data"> into React island props. Map them onto the old
        product_data keys so everything downstream (the loader's mapping, the updater's writer) is
        unchanged. Adds superseded_part_numbers, which the old format didn't expose."""
        offer = self._island(soup, 'product_offer')
        overview = self._island(soup, 'product_overview')
        media = self._island(soup, 'product_media')
        identity = offer.get('identity') or {}
        pricing = offer.get('pricing') or {}
        spec = next((sec.get('payload') or {} for sec in overview.get('sections') or []
                     if sec.get('id') == 'specifications'), {})

        def blank(v):
            return None if v in (None, '', 'None') else v

        images = []
        for img in media.get('productImages') or []:
            entry = {k: ({'url': img[k]} if img.get(k) else None) for k in ('main', 'preview', 'thumb')}
            entry.update(type=img.get('type'), image_id=img.get('id'), caption=blank(img.get('caption')))
            images.append(entry)

        hazmat = blank(spec.get('hazmat'))
        return {
            'title': identity.get('title') or (offer.get('product') or {}).get('title') or '',
            'sku': (offer.get('product') or {}).get('sku') or blank(spec.get('sku')),
            'msrp': blank(pricing.get('rawMsrp')),
            'price': blank(pricing.get('rawPrice')),
            'also_known_as': blank(spec.get('oemPartNumbers')),
            'description': blank(identity.get('description')),
            'positions': blank(spec.get('positions')),
            'applications': blank(spec.get('applications')),
            'notes': blank(spec.get('disclaimer')),
            'is_hazmat': None if hazmat is None else str(hazmat).lower() in ('true', '1', 'yes'),
            'superseded_part_numbers': blank(spec.get('supersededPartNumbers')),
            'images': images,
            'source_format': 'react_islands',
        }
