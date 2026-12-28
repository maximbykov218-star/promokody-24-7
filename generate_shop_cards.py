"""Generate neutral shop title images for our catalog, not merchant logos.
Uses locally installed DejaVu Sans and Noto Color Emoji; generated JPGs are bundled.
Run with Pillow available and standard font locations or override paths.
"""
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile, ZIP_STORED
import os
from PIL import Image, ImageDraw, ImageFont
from shop_catalog import STATIC_SHOPS
from shop_visuals import asset_name, icon, ARCHIVE

FONT = os.getenv("CARD_FONT", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")
EMOJI = os.getenv("CARD_EMOJI_FONT", "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf")
COLOR = {"market":"#3778F5","food":"#12B886","electronics":"#467AE9","fashion":"#AC59CE",
         "beauty":"#DF668D","kids":"#FF9D3A","home":"#37A6AC","sport":"#75B44C",
         "mobility":"#F9CA3F","books":"#F59946","travel":"#45BCE4","cinema":"#9968EC","digital":"#567EE8"}

def art(shop):
    im=Image.new("RGB",(900,300),"#102750")
    d=ImageDraw.Draw(im)
    d.rounded_rectangle((14,14,886,286),radius=33,fill="#18376C")
    d.rounded_rectangle((32,32,868,268),radius=26,outline="#385A94",width=2)
    d.rounded_rectangle((685,50,837,248),radius=28,fill=COLOR[shop.category])
    d.text((58,55),"ПРОМОКОДЫ 24/7",font=ImageFont.truetype(FONT,24),fill="#FFD95B")
    name=shop.name
    size=58
    while size>24 and d.textlength(name,font=ImageFont.truetype(FONT,size))>590:
        size-=2
    d.text((58,105),name,font=ImageFont.truetype(FONT,size),fill="#FFFFFF")
    d.text((58,212),"КАТАЛОГ  •  УСЛОВИЯ И СРОКИ",font=ImageFont.truetype(FONT,20),fill="#B7CAE7")
    em=Image.new("RGBA",(140,140))
    ed=ImageDraw.Draw(em)
    ef=ImageFont.truetype(EMOJI,109)
    ed.text((70,70),icon(shop.name),font=ef,embedded_color=True,anchor="mm")
    im.paste(em,(691,79),em)
    return im

if __name__=="__main__":
    with ZipFile(ARCHIVE,"w",compression=ZIP_STORED) as z:
        for shop in STATIC_SHOPS:
            data=BytesIO(); art(shop).save(data,"JPEG",quality=84,optimize=True)
            z.writestr(asset_name(shop.name),data.getvalue())
    print(f"{len(STATIC_SHOPS)} title cards: {ARCHIVE.stat().st_size} bytes")
