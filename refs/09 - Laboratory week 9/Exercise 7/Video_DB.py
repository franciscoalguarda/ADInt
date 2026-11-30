from flask_sqlalchemy import SQLAlchemy


DATABASE_FILE = "ytVideos.sqlite"
db = SQLAlchemy()

#Declaration of data
class YTVideo(db.Model):
    __tablename__ = 'YTVideo'
    id = db.Column(db.Integer, primary_key=True)
    description = db.Column(db.String)
    url = db.Column(db.String)
    views = db.Column(db.Integer, default=0)

    def __repr__(self):
        return "<YouTubeVideo (id=%d Description=%s, URL=%s, Views=%s>" % (
                                self.id, self.description, self.url,  self.views)

    def to_dictionary(self):
        return {"video_id": self.id, "description": self.description, "url": self.url, "views": self.views}


def listVideos():
    return db.session.query(YTVideo).all()

def listVideosDICT():
    ret_list = []
    lv = listVideos()
    for v in lv:
        vd = v.to_dictionary()
        del(vd["url"])
        ret_list.append(vd)
    return ret_list

def getVideo(id):
    return db.session.query(YTVideo).filter(YTVideo.id == id).first()

def getVideoDICT(id):
    return getVideo(id).to_dictionary()

def newVideoView(id):
    b = getVideo(id)
    b.views+=1
    db.session.commit()
    return b.views


def newVideo(description , url):
    vid = YTVideo(description = description, url = url)
    try:
        db.session.add(vid)
        db.session.commit()
        print(vid.id)
        return vid.id
    except:
        return None



if __name__ == "__main__":
    pass
